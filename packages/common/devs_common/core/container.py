"""Container management and lifecycle operations."""

import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union
import subprocess

from ..agents import AgentSpec, get_agent
from ..config import BaseConfig


def _parse_docker_timestamp(timestamp: str) -> datetime:
    """Parse Docker timestamp which may have nanosecond precision.

    Docker on Linux can return timestamps with 9 decimal places (nanoseconds),
    but Python's fromisoformat() only handles up to 6 (microseconds).

    Args:
        timestamp: ISO format timestamp string from Docker

    Returns:
        datetime object
    """
    # Replace Z with +00:00 for timezone handling
    timestamp = timestamp.replace('Z', '+00:00')

    # Truncate nanoseconds to microseconds if present
    # Match pattern: digits after decimal point before timezone
    match = re.match(r'(.+\.\d{6})\d*([+-]\d{2}:\d{2})$', timestamp)
    if match:
        timestamp = match.group(1) + match.group(2)

    return datetime.fromisoformat(timestamp)


from ..exceptions import ContainerError, DockerError
from ..utils.docker_client import DockerClient
from ..utils.devcontainer import DevContainerCLI
from ..utils.devcontainer_template import get_template_dir
from ..utils.console import get_console
from ..devs_config import DevsConfigLoader
from ..utils.config_hash import compute_env_config_hash, compute_devcontainer_hash, get_env_mount_path
from .project import Project

# Initialize console based on environment
console = get_console()


def make_tunnel_name(container_name: str) -> str:
    """Derive a VS Code tunnel name from a container name (max 20 chars).

    VS Code tunnel names have a 20 character limit. We keep the dev name
    suffix and shorten the project portion if needed.

    Container names are like dev-ideonate-devs-sally.
    """
    name = container_name.replace(".", "-").replace("_", "-")
    if len(name) <= 20:
        return name
    # Keep the last segment (dev name) and truncate the rest
    parts = name.rsplit("-", 1)
    if len(parts) == 2:
        suffix = f"-{parts[1]}"
        budget = 20 - len(suffix)
        if budget >= 3:
            return parts[0][:budget].rstrip("-") + suffix
    return name[:20]


def get_container_workspace_dir(container_name: str) -> str:
    """Derive the workspace path inside a container from its name.

    Container name 'dev-ideonate-devs-bob' -> '/workspaces/ideonate-devs-bob'.
    """
    if container_name.startswith("dev-"):
        workspace_name = container_name[4:]
    else:
        workspace_name = container_name
    return f"/workspaces/{workspace_name}"


def kill_tunnel_processes(container_name: str) -> None:
    """Kill all tunnel processes in a container.

    Uses both 'code tunnel kill' (service-level) and pkill (process-level)
    to ensure detached shell wrappers and tunnel processes are fully terminated.
    """
    subprocess.run(
        ['docker', 'exec', container_name, '/usr/local/bin/code', 'tunnel', 'kill'],
        capture_output=True
    )
    subprocess.run(
        ['docker', 'exec', container_name, 'pkill', '-f', 'code tunnel'],
        capture_output=True
    )


class ContainerInfo:
    """Information about a devcontainer."""
    
    def __init__(
        self,
        name: str,
        dev_name: str,
        project_name: str,
        status: str,
        container_id: str = "",
        created: Optional[datetime] = None,
        labels: Optional[Dict[str, str]] = None
    ) -> None:
        self.name = name
        self.dev_name = dev_name
        self.project_name = project_name
        self.status = status
        self.container_id = container_id
        self.created = created
        self.labels = labels or {}


class ContainerManager:
    """Manages Docker containers for devcontainer environments."""
    
    def __init__(self, project: Project, config: Optional[BaseConfig] = None) -> None:
        """Initialize container manager.
        
        Args:
            project: Project instance
            config: Configuration instance (optional)
        """
        self.project = project
        self.config = config
        self.docker = DockerClient()
        self.devcontainer = DevContainerCLI(config)
    
    def _get_container_info(self, dev_name: str, live: bool = False) -> Dict[str, str]:
        """Get container names and paths for a dev environment.
        
        Args:
            dev_name: Development environment name
            live: Whether container is in live mode
            
        Returns:
            Dictionary with container_name, workspace_name, container_workspace_dir
        """
        project_prefix = self.config.project_prefix if self.config else "dev"
        container_name = self.project.get_container_name(dev_name, project_prefix)
        
        # In live mode, workspace name is determined differently
        if live:
            # This would need workspace_dir parameter to get workspace_dir.name
            # For now, keep it simple and let callers handle live mode logic
            workspace_name = self.project.get_workspace_name(dev_name)
        else:
            workspace_name = self.project.get_workspace_name(dev_name)
        
        container_workspace_dir = f"/workspaces/{workspace_name}"
        
        return {
            "container_name": container_name,
            "workspace_name": workspace_name, 
            "container_workspace_dir": container_workspace_dir
        }
    
    def _get_project_labels(self, dev_name: str, live: bool = False) -> Dict[str, str]:
        """Get standard project labels for container operations.
        
        Args:
            dev_name: Development environment name
            live: Whether container is in live mode
            
        Returns:
            Dictionary of labels
        """
        labels = {
            "devs.project": self.project.info.name,
            "devs.dev": dev_name,
        }

        # Add live mode label if applicable
        if live:
            labels["devs.live"] = "true"

        return labels
    
    def should_rebuild_image(self, dev_name: str, project_labels: dict) -> Tuple[bool, str]:
        """Check if devcontainer image should be rebuilt based on content hash.

        Compares the content hash of devcontainer files against the hash stored
        in the existing container's label. This avoids false positives from fresh
        checkouts, rebases, or other operations that update file timestamps without
        changing the actual content.

        Args:
            dev_name: Development environment name
            project_labels: Labels used to find the existing container

        Returns:
            Tuple of (should_rebuild, reason)
        """
        try:
            current_hash = compute_devcontainer_hash(self.project.project_dir)

            # Look for an existing container to compare against
            existing_containers = self.docker.find_containers_by_labels(project_labels)
            if not existing_containers:
                return False, "No existing container to compare against"

            existing_container = existing_containers[0]
            existing_labels = existing_container.get('labels', {})
            stored_hash = existing_labels.get('devs.devcontainer-hash', '')

            if not stored_hash:
                # No hash stored yet — don't trigger a rebuild speculatively
                return False, "No devcontainer hash label on existing container"

            if stored_hash != current_hash:
                return True, f"Devcontainer files changed ({stored_hash} → {current_hash})"

            return False, "Devcontainer files unchanged"

        except (DockerError, OSError) as e:
            console.print(f"[yellow]Warning: Could not check image rebuild status: {e}[/yellow]")
            return False, "Could not determine rebuild status"
    
    def ensure_container_running(
        self,
        dev_name: str,
        workspace_dir: Path,
        force_rebuild: bool = False,
        check_rebuild: bool = True,
        debug: bool = False,
        live: bool = False,
        extra_env: Optional[Dict[str, str]] = None
    ) -> bool:
        """Ensure a container is running for the specified dev environment.

        Args:
            dev_name: Development environment name
            workspace_dir: Workspace directory path
            force_rebuild: Force rebuild even if not needed
            check_rebuild: Automatically rebuild if devcontainer files have changed.
                Set to False (e.g. for the CLI) to only rebuild when force_rebuild=True.
            debug: Show debug output for devcontainer operations
            live: Whether to use live mode (mount current directory instead of copying)
            extra_env: Additional environment variables to pass to container

        Returns:
            True if container is running successfully

        Raises:
            ContainerError: If container operations fail
        """
        workspace_info = self._get_container_info(dev_name, live)
        container_name = workspace_info["container_name"]
        project_labels = self._get_project_labels(dev_name, live)

        try:
            # Check if we need to rebuild
            if check_rebuild:
                rebuild_needed, rebuild_reason = self.should_rebuild_image(dev_name, project_labels)
            else:
                rebuild_needed, rebuild_reason = False, "Auto-rebuild disabled"
            if rebuild_needed or force_rebuild:
                if force_rebuild:
                    console.print(f"   🔄 Forcing image rebuild for {dev_name}...")
                else:
                    console.print(f"   🔄 {rebuild_reason}, rebuilding image...")
                
                # Stop existing container if running
                existing_containers = self.docker.find_containers_by_labels(project_labels)
                for existing_container in existing_containers:
                    if debug:
                        console.print(f"[dim]Stopping container: {existing_container['name']}[/dim]")
                    self.docker.stop_container(existing_container['name'])
                    if debug:
                        console.print(f"[dim]Removing container: {existing_container['name']}[/dim]")
                    self.docker.remove_container(existing_container['name'])
            
            # Compute current config hashes for comparison
            env_mount_path = get_env_mount_path(self.project.info.name)
            current_config_hash = compute_env_config_hash(self.project.info.name)
            current_devcontainer_hash = compute_devcontainer_hash(self.project.project_dir)
            console.print(f"   📁 Env mount: {env_mount_path} (hash: {current_config_hash})")

            # Check if container is already running
            if debug:
                console.print(f"[dim]Checking for existing containers with labels: {project_labels}[/dim]")
            existing_containers = self.docker.find_containers_by_labels(project_labels)
            config_hash_changed = False

            if existing_containers and not (rebuild_needed or force_rebuild):
                existing_container = existing_containers[0]
                existing_labels = existing_container.get('labels', {})
                existing_is_live = existing_labels.get('devs.live') == 'true'
                existing_config_hash = existing_labels.get('devs.config-hash', '')

                console.print(f"   🔍 Found container: {existing_container['name']} (status: {existing_container['status']}, hash: {existing_config_hash or 'none'})")

                # Check if config hash has changed (only when auto-rebuild checks are enabled)
                if existing_config_hash and existing_config_hash != current_config_hash:
                    if check_rebuild:
                        config_hash_changed = True
                        console.print(f"   🔄 Config hash changed ({existing_config_hash} → {current_config_hash}), will restart container")
                    else:
                        console.print(f"   ℹ️  Env config has changed since container was created — use --rebuild-if-changed to restart")

                # Check devcontainer hash when not rebuilding, to inform user of changes
                if not check_rebuild:
                    existing_devcontainer_hash = existing_labels.get('devs.devcontainer-hash', '')
                    if existing_devcontainer_hash and existing_devcontainer_hash != current_devcontainer_hash:
                        console.print(f"   ℹ️  Devcontainer files have changed since image was built — use --rebuild-if-changed to rebuild")

                # Check if existing container matches the requested mode
                if existing_is_live != live:
                    mode_str = "live" if live else "workspace copy"
                    existing_mode_str = "live" if existing_is_live else "workspace copy"
                    raise ContainerError(
                        f"Container {dev_name} already exists in {existing_mode_str} mode, "
                        f"but {mode_str} mode was requested. Stop the container first with: devs stop {dev_name}"
                    )

                if existing_container['status'] == 'running' and not config_hash_changed:
                    console.print(f"   ✅ Container already running with matching config, reusing")
                    return True
                elif config_hash_changed:
                    # Config changed, need to restart container
                    console.print(f"   🛑 Stopping container for restart...")
                    self.docker.stop_container(existing_container['name'])
                    self.docker.remove_container(existing_container['name'], force=True)
                else:
                    # Container exists but not running with matching config, just restart it
                    console.print(f"   🔄 Restarting stopped container...")
                    self.docker.start_container(existing_container['name'])
                    self._run_post_start(existing_container['name'])
                    console.print(f"   ✅ Container restarted successfully")
                    return True
            else:
                if rebuild_needed or force_rebuild:
                    console.print(f"   🔨 Rebuild needed (devcontainer files changed or force_rebuild)")
                else:
                    console.print(f"   📦 No existing container found, will create new one")
            
            console.print(f"   🚀 Starting container for {dev_name}...")
            
            # Determine config path based on whether .devcontainer was copied to workspace
            config_path = None
            workspace_devcontainer = workspace_dir / ".devcontainer"
            project_devcontainer = self.project.project_dir / ".devcontainer"
            
            if project_devcontainer.exists() and DevsConfigLoader.load(
                self.project.info.name
            ).host_devcontainer:
                config_path = project_devcontainer / "devcontainer.json"
            elif workspace_devcontainer.exists():
                # .devcontainer was copied to workspace, use it (config_path = None)
                config_path = None
            elif project_devcontainer.exists():
                # .devcontainer exists in project but not copied (gitignored), use original
                config_path = project_devcontainer / "devcontainer.json"
            else:
                # No .devcontainer in project, use devs template
                config_path = get_template_dir() / "devcontainer.json"
            
            # Start devcontainer
            container_workspace_name = workspace_info["workspace_name"]
            success = self.devcontainer.up(
                workspace_folder=workspace_dir,
                dev_name=dev_name,
                project_name=self.project.info.name,
                container_workspace_name=container_workspace_name,
                git_remote_url=self.project.info.git_remote_url,
                # Skip the build cache only for a forced rebuild. When the devcontainer
                # files changed, the layer cache rebuilds just the changed steps.
                rebuild=force_rebuild,
                remove_existing=True,
                debug=debug,
                config_path=config_path,
                live=live,
                extra_env=extra_env,
                config_hash=current_config_hash,
                devcontainer_hash=current_devcontainer_hash
            )
            
            if not success:
                raise ContainerError(f"Failed to start devcontainer for {dev_name}")
            
            # Get the created container and verify it's healthy
            if debug:
                console.print(f"[dim]Looking for created containers with labels: {project_labels}[/dim]")
            created_containers = self.docker.find_containers_by_labels(project_labels)
            if not created_containers:
                raise ContainerError(f"No container found after devcontainer up for {dev_name}")
            
            created_container = created_containers[0]
            container_name_actual = created_container['name']
            
            if debug:
                console.print(f"[dim]Found created container: {container_name_actual}[/dim]")
            
            # Test container health
            console.print(f"   🔍 Checking container health for {dev_name}...")
            if debug:
                console.print(f"[dim]Running health check: docker exec {container_name_actual} echo 'Container ready'[/dim]")
            if not self.docker.exec_command(container_name_actual, "echo 'Container ready'"):
                raise ContainerError(f"Container {dev_name} is not responding")
            
            # Rename container if needed
            if container_name_actual != container_name:
                try:
                    if debug:
                        console.print(f"[dim]Renaming container from {container_name_actual} to {container_name}[/dim]")
                    self.docker.rename_container(container_name_actual, container_name)
                except DockerError:
                    console.print(f"   ⚠️  Could not rename container to {container_name}")
            
            console.print(f"   ✅ Started: {dev_name}")
            return True
            
        except (DockerError, ContainerError) as e:
            # Clean up any failed containers
            try:
                failed_containers = self.docker.find_containers_by_labels(project_labels)
                for container_info in failed_containers:
                    self.docker.stop_container(container_info['name'])
                    self.docker.remove_container(container_info['name'])
            except DockerError:
                pass
            
            raise ContainerError(f"Failed to ensure container running for {dev_name}: {e}")
    
    def _run_post_start(self, container_name: str) -> None:
        """Run the container's postStart hook after a raw Docker start.

        ``postStartCommand`` is a devcontainer-CLI concept: it fires on ``devcontainer
        up`` and on a Dev Containers attach, but a plain ``docker start`` (which is how
        we resume an already-built container) runs only PID 1 and skips it entirely.
        Without this the hook's whole point is lost on the commonest restart path —
        tailscaled and the tailnet node stay down, and VS Code settings aren't
        re-deployed. The script is idempotent, so running it again is harmless. Never
        raises: a container without the devs template simply has no such script.

        The hook's identity env (``DEVS_PROJECT_NAME``/``DEVCONTAINER_NAME``) comes from
        devcontainer.json ``remoteEnv``, which only the devcontainer CLI injects — a raw
        exec sees neither. Without them start-tailscale.sh falls through to its
        ``devcontainer`` default and the node rejoins the tailnet as ``devs-devcontainer``
        (then clash-suffixed ``-1``, ``-2``…) instead of ``devs-<project>-<dev>`` — so
        every name anyone SSHes to breaks on each host reboot. Re-derive them from the
        labels set at creation, which are the container's own record of that identity.
        """
        environment = {}
        try:
            labels = self.docker.get_container_labels(container_name)
            project = labels.get("devs.project", "")
            dev = labels.get("devs.dev", "")
            if project and dev:
                environment = {
                    "DEVS_PROJECT_NAME": project,
                    "DEVCONTAINER_NAME": dev,
                }
        except Exception:
            pass  # fall back to the hook's own defaults

        try:
            self.docker.exec_command(
                container_name,
                "/usr/local/bin/post-start.sh",
                environment=environment or None,
            )
        except Exception:
            pass  # not a devs-template container / exec unavailable

    def _deregister_tailnet_node(self, container_name: str, container_id: str) -> None:
        """Best-effort tailnet cleanup when a container is destroyed (not just stopped).

        Ephemeral Tailscale nodes auto-reap when the container stops, but that lags a
        few minutes — long enough that an immediate recreate gets a clash-suffixed name
        (…-eamonn-1). A graceful ``tailscale logout`` while the container is STILL UP
        deregisters the node now, freeing the name for reuse. Then prune the writeback
        handshake file start-tailscale.sh left in the env mount (nothing else reaps it;
        the ``devs vscode`` resolver only reads files for containers that still exist, so
        a missed prune is self-correcting). Never raises — teardown must not be blocked
        by tailnet cleanup, and non-tailnet containers simply no-op here.
        """
        # 1. Graceful logout while the daemon is still alive (frees the tailnet name now).
        try:
            self.docker.exec_command(container_name, "sudo -n /usr/local/bin/ts-cli.sh logout")
        except Exception:
            pass  # no tailscale in this container / daemon down / exec unavailable

        # 2. Prune the handshake file (keyed by the container's short id == its hostname).
        try:
            nodes_dir = get_env_mount_path(self.project.info.name) / "ts-nodes"
            if nodes_dir.is_dir():
                for handshake in nodes_dir.glob("*.json"):
                    if container_id and container_id.startswith(handshake.stem):
                        handshake.unlink()
        except Exception:
            pass

    def stop_container(self, dev_name: str, remove: bool = True) -> bool:
        """Stop a container by labels, optionally removing it.

        Args:
            dev_name: Development environment name
            remove: If True (default), also remove the container after stopping.
                If False, only stop the container (it can be restarted later).

        Returns:
            True if container was stopped (and removed if requested)
        """
        project_labels = self._get_project_labels(dev_name)

        try:
            existing_containers = self.docker.find_containers_by_labels(project_labels)

            if existing_containers:
                for container_info in existing_containers:
                    container_name = container_info['name']

                    if remove:
                        # Free the tailnet node + handshake BEFORE stopping — logout
                        # needs the container's tailscaled still running.
                        self._deregister_tailnet_node(container_name, container_info.get('id', ''))

                    try:
                        self.docker.stop_container(container_name)
                    except DockerError as stop_e:
                        console.print(f"   ⚠️  Stop failed for {container_name}: {stop_e}")

                    if remove:
                        try:
                            self.docker.remove_container(container_name)
                        except DockerError as remove_e:
                            console.print(f"   ⚠️  Remove failed for {container_name}: {remove_e}")

                if remove:
                    console.print(f"   ✅ Stopped and removed: {dev_name}")
                else:
                    console.print(f"   ✅ Stopped: {dev_name}")
                return True
            else:
                console.print(f"   ⚠️  No containers found for {dev_name}")
                return False

        except DockerError as e:
            console.print(f"   ❌ Error stopping {dev_name}: {e}")
            return False
    
    def list_containers(self) -> List[ContainerInfo]:
        """List all containers for the current project.
        
        Returns:
            List of ContainerInfo objects
        """
        try:
            project_labels = {
                "devs.project": self.project.info.name
            }
            
            containers = self.docker.find_containers_by_labels(project_labels)
            
            result = []
            for container_data in containers:
                dev_name = container_data['labels'].get('devs.dev', 'unknown')
                
                container_info = ContainerInfo(
                    name=container_data['name'],
                    dev_name=dev_name,
                    project_name=self.project.info.name,
                    status=container_data['status'],
                    container_id=container_data['id'],
                    created=_parse_docker_timestamp(container_data['created']),
                    labels=container_data['labels']
                )
                
                result.append(container_info)
            
            return result
            
        except DockerError as e:
            raise ContainerError(f"Failed to list containers: {e}")

    @staticmethod
    def list_all_containers() -> List[ContainerInfo]:
        """List all devs-managed containers across all projects.

        Returns:
            List of ContainerInfo objects sorted by project name then dev name
        """
        try:
            docker_client = DockerClient()
            containers = docker_client.find_containers_by_labels({"devs.managed": "true"})

            result = []
            for container_data in containers:
                dev_name = container_data['labels'].get('devs.dev', 'unknown')
                project_name = container_data['labels'].get('devs.project', 'unknown')

                container_info = ContainerInfo(
                    name=container_data['name'],
                    dev_name=dev_name,
                    project_name=project_name,
                    status=container_data['status'],
                    container_id=container_data['id'],
                    created=_parse_docker_timestamp(container_data['created']),
                    labels=container_data['labels']
                )

                result.append(container_info)

            result.sort(key=lambda c: (c.project_name, c.dev_name))
            return result

        except DockerError as e:
            raise ContainerError(f"Failed to list containers: {e}")

    def find_aborted_containers(self, all_projects: bool = False) -> List[ContainerInfo]:
        """Find aborted devs containers that failed during setup.
        
        Args:
            all_projects: If True, find aborted containers for all projects
            
        Returns:
            List of ContainerInfo objects for aborted containers
        """
        try:
            # Look for containers with devs labels that are in failed states
            base_labels = {"devs.managed": "true"}
            if not all_projects:
                base_labels["devs.project"] = self.project.info.name
            
            containers = self.docker.find_containers_by_labels(base_labels)
            
            aborted_containers = []
            for container_data in containers:
                dev_name = container_data['labels'].get('devs.dev', 'unknown')
                project_name = container_data['labels'].get('devs.project', 'unknown')
                status = container_data['status'].lower()
                container_name = container_data['name']
                
                # Consider containers aborted if they are:
                # 1. In failed states: exited, dead, created but never started
                # 2. Running but with wrong name (indicates setup failure)
                is_failed_status = status in ['exited', 'dead', 'created']
                
                # Check if container has expected name for its dev environment
                expected_container_info = self._get_container_info(dev_name)
                expected_name = expected_container_info["container_name"]
                has_wrong_name = container_name != expected_name and dev_name != 'unknown'
                
                if is_failed_status or has_wrong_name:
                    container_info = ContainerInfo(
                        name=container_name,
                        dev_name=dev_name,
                        project_name=project_name,
                        status=container_data['status'],
                        container_id=container_data['id'],
                        created=_parse_docker_timestamp(container_data['created']),
                        labels=container_data['labels']
                    )
                    
                    aborted_containers.append(container_info)
            
            return aborted_containers
            
        except DockerError as e:
            raise ContainerError(f"Failed to find aborted containers: {e}")
    
    def remove_aborted_containers(self, containers: List[ContainerInfo]) -> int:
        """Remove a list of aborted containers.
        
        Args:
            containers: List of ContainerInfo objects to remove
            
        Returns:
            Number of containers successfully removed
        """
        removed_count = 0
        
        for container in containers:
            try:
                console.print(f"   🗑️  Removing aborted container: {container.name} ({container.status})")

                # Best-effort tailnet cleanup (logout if still up + prune handshake file).
                self._deregister_tailnet_node(container.name, container.container_id or '')

                # Stop container first if it's running
                if container.status.lower() in ['running', 'restarting']:
                    console.print(f"   🛑 Stopping running container: {container.name}")
                    self.docker.stop_container(container.name)
                
                # Remove the container
                self.docker.remove_container(container.name)
                removed_count += 1
                
            except DockerError as e:
                console.print(f"   ❌ Failed to remove {container.name}: {e}")
                continue
        
        return removed_count
    
    def _prepare_container_exec(self, dev_name: str, workspace_dir: Path, debug: bool = False, live: bool = False, extra_env: Optional[Dict[str, str]] = None, reuse_existing: bool = False) -> Tuple[str, str]:
        """Prepare container for exec operations (shared by exec_shell and exec_command).

        Args:
            dev_name: Development environment name
            workspace_dir: Workspace directory path
            debug: Show debug output for devcontainer operations
            live: Whether the container is in live mode
            extra_env: Additional environment variables to pass to container
            reuse_existing: If True, use existing container as-is (starting
                it if stopped) without rebuilding. Only creates a new
                container if none exists. Used by tunnel commands to
                avoid accidentally destroying work in the container.

        Returns:
            Tuple of (container_name, container_workspace_dir)

        Raises:
            ContainerError: If container preparation fails
        """
        # Get initial container info (may be updated based on existing container mode)
        workspace_info = self._get_container_info(dev_name, live)
        container_name = workspace_info["container_name"]

        # Check if container already exists and detect its mode
        project_labels = self._get_project_labels(dev_name)
        existing_containers = self.docker.find_containers_by_labels(project_labels)
        if existing_containers:
            existing_container = existing_containers[0]
            existing_labels = existing_container.get('labels', {})
            existing_is_live = existing_labels.get('devs.live') == 'true'
            # Use the existing container's mode
            live = existing_is_live

        # In live mode, use the host folder name; otherwise use constructed name
        if live:
            workspace_name = workspace_dir.name
        else:
            workspace_name = workspace_info["workspace_name"]
        container_workspace_dir = f"/workspaces/{workspace_name}"

        if reuse_existing and existing_containers:
            # Use existing container as-is (start if stopped, but never rebuild)
            status = existing_containers[0].get('status', '')
            if status != 'running':
                container_id = existing_containers[0].get('name', container_name)
                console.print(f"   ▶️  Starting stopped container: {container_id}")
                self.docker.start_container(container_id)
                self._run_post_start(container_id)
        else:
            # Ensure container is running (may create/restart as needed, but never auto-rebuild)
            if not self.ensure_container_running(dev_name, workspace_dir, check_rebuild=False, debug=debug, live=live, extra_env=extra_env):
                raise ContainerError(f"Failed to start container for {dev_name}")

        return container_name, container_workspace_dir
    
    def exec_shell(self, dev_name: str, workspace_dir: Path, debug: bool = False, live: bool = False) -> None:
        """Execute a shell in the container.
        
        Args:
            dev_name: Development environment name
            workspace_dir: Workspace directory path
            debug: Show debug output for devcontainer operations
            live: Whether the container is in live mode
            
        Raises:
            ContainerError: If shell execution fails
        """
        try:
            # Prepare container for execution
            container_name, container_workspace_dir = self._prepare_container_exec(
                dev_name, workspace_dir, debug=debug, live=live
            )

            console.print(f"🐚 Opening shell in: {dev_name} (container: {container_name})")
            console.print(f"   Workspace: {container_workspace_dir}")
            
            # Use docker exec to get an interactive shell
            # Start in the specific workspace directory using shell command
            shell_cmd = f"cd {container_workspace_dir} && exec /bin/zsh"
            cmd = [
                'docker', 'exec', '-it',
                container_name, 
                '/bin/bash', '-c', shell_cmd
            ]
            
            if debug:
                console.print(f"[dim]Running: {' '.join(cmd)}[/dim]")
            
            subprocess.run(cmd, check=True)
            
        except (DockerError, subprocess.SubprocessError) as e:
            raise ContainerError(f"Failed to exec shell in {dev_name}: {e}")
    
    def exec_command(self, dev_name: str, workspace_dir: Path, command: str, stdin_input: Optional[str] = None, debug: bool = False, stream: bool = True, live: bool = False, extra_env: Optional[Dict[str, str]] = None) -> tuple[bool, str, str, int]:
        """Execute a command in the container.

        Args:
            dev_name: Development environment name
            workspace_dir: Workspace directory path
            command: Command to execute
            stdin_input: Optional input to send via stdin
            debug: Show debug output for devcontainer operations
            stream: Stream output to console in real-time
            live: Whether the container is in live mode
            extra_env: Additional environment variables to pass to container

        Returns:
            Tuple of (success, stdout, stderr, exit_code)

        Raises:
            ContainerError: If command execution fails
        """
        try:
            # Prepare container for execution
            container_name, container_workspace_dir = self._prepare_container_exec(
                dev_name, workspace_dir, debug=debug, live=live, extra_env=extra_env
            )
            
            # Only print status messages if not in webhook mode (or if streaming)
            if os.environ.get('DEVS_WEBHOOK_MODE') != '1' or stream:
                console.print(f"🔧 Running command in: {dev_name} (container: {container_name})")
                console.print(f"   Workspace: {container_workspace_dir}")
                console.print(f"   Command: {command}")
            
            # Execute command in the container
            # Use same pattern as exec_shell: cd to workspace directory then run command
            # Explicitly source .zshrc to ensure environment is set up properly
            # Redirect source output to stderr to avoid corrupting stdout (important for webhook JSON output)
            full_cmd = f"source ~/.zshrc >/dev/stderr 2>&1 && cd {container_workspace_dir} && {command}"
            cmd = [
                'docker', 'exec', '-i',  # -i for stdin, no TTY
                container_name,
                '/bin/zsh', '-c', full_cmd  # Use zsh with explicit sourcing
            ]
            
            if debug:
                console.print(f"[dim]Running: {' '.join(cmd)}[/dim]")
            
            if stream:
                # Stream output in real-time
                process = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1  # Line buffered
                )
                
                # Send stdin input if provided and close stdin
                if process.stdin and stdin_input:
                    # Ensure stdin input ends with newline for proper command termination
                    if not stdin_input.endswith('\n'):
                        stdin_input = stdin_input + '\n'
                    process.stdin.write(stdin_input)
                    process.stdin.close()
                elif process.stdin:
                    process.stdin.close()
                
                # Collect output while streaming
                stdout_lines = []
                stderr_lines = []
                
                # Stream stdout
                if process.stdout:
                    for line in iter(process.stdout.readline, ''):
                        line = line.rstrip()
                        if line:
                            console.print(line)  # Stream to console
                            stdout_lines.append(line)
                    process.stdout.close()
                
                # Wait for process to complete
                process.wait()
                
                # Collect any stderr
                if process.stderr:
                    stderr_content = process.stderr.read()
                    if stderr_content:
                        console.print(f"[red]Error: {stderr_content}[/red]")
                        stderr_lines.append(stderr_content)
                    process.stderr.close()
                
                stdout = '\n'.join(stdout_lines)
                stderr = '\n'.join(stderr_lines)
                success = process.returncode == 0
                exit_code = process.returncode

            else:
                # Non-streaming mode (original behavior)
                process = subprocess.run(
                    cmd,
                    input=stdin_input if stdin_input else None,  # text=True means subprocess handles encoding
                    capture_output=True,
                    text=True
                )
                
                stdout = process.stdout if process.stdout else ""
                stderr = process.stderr if process.stderr else ""
                success = process.returncode == 0
                exit_code = process.returncode

            if debug:
                console.print(f"[dim]Command exit code: {process.returncode}[/dim]")
                if not stream:  # Only show this in debug if not already streamed
                    if stdout:
                        console.print(f"[dim]Command stdout: {stdout[:200]}...[/dim]")
                    if stderr:
                        console.print(f"[dim]Command stderr: {stderr[:200]}...[/dim]")
            
            if not success and stdout:
                # If stderr is empty but stdout contains error patterns, use stdout as error
                if not stderr:
                    stderr = stdout

            return success, stdout, stderr, exit_code

        except (DockerError, subprocess.SubprocessError) as e:
            raise ContainerError(f"Failed to exec command in {dev_name}: {e}")
    
    def exec_agent(self, agent: Union[str, AgentSpec], dev_name: str, workspace_dir: Path, prompt: str, debug: bool = False, stream: bool = True, live: bool = False, extra_env: Optional[Dict[str, str]] = None) -> tuple[bool, str, str, int]:
        """Execute a coding agent (Claude, Codex, Hermes, ...) in the container.

        Args:
            agent: Agent name from ``devs_common.agents.AGENTS``, or an ``AgentSpec``
            dev_name: Development environment name
            workspace_dir: Workspace directory path
            prompt: Prompt to send to the agent (passed on stdin)
            debug: Show debug output for devcontainer operations
            stream: Stream output to console in real-time
            live: Whether the container is in live mode
            extra_env: Additional environment variables to pass to container

        Returns:
            Tuple of (success, stdout, stderr, exit_code)

        Raises:
            ValueError: If the agent name is not registered
            ContainerError: If agent execution fails
        """
        spec = get_agent(agent) if isinstance(agent, str) else agent
        return self.exec_command(
            dev_name=dev_name,
            workspace_dir=workspace_dir,
            command=spec.command,
            stdin_input=prompt,
            debug=debug,
            stream=stream,
            live=live,
            extra_env=extra_env
        )

    def _get_tunnel_name(self, dev_name: str) -> str:
        """Generate a VS Code tunnel name for this project/dev combo."""
        container_name = self.project.get_container_name(
            dev_name, self.config.project_prefix if self.config else "dev"
        )
        return make_tunnel_name(container_name)

    def _run_tunnel_auth(self, container_name: str, debug: bool = False) -> bool:
        """Run interactive VS Code tunnel authentication in a container.

        Returns:
            True if authentication succeeded
        """
        console.print("[yellow]Follow the prompts to authenticate:[/yellow]")
        console.print("   1. A URL and code will be displayed")
        console.print("   2. Open the URL in your browser")
        console.print("   3. Enter the code to authenticate with GitHub/Microsoft")
        console.print("")

        cmd = [
            'docker', 'exec', '-it',
            container_name,
            '/usr/local/bin/code', 'tunnel', 'user', 'login',
            '--provider', 'github'
        ]

        if debug:
            console.print(f"[dim]Running: {' '.join(cmd)}[/dim]")

        result = subprocess.run(cmd, check=False)

        if result.returncode == 0:
            console.print("")
            console.print("[bold green]Authentication successful![/bold green]")
            console.print("   Auth persists across container stop/restart cycles.")
            return True
        else:
            console.print("")
            console.print("[yellow]Authentication was cancelled or failed.[/yellow]")
            return False

    def _kill_tunnel_processes(self, container_name: str) -> None:
        """Kill all tunnel processes in the container."""
        kill_tunnel_processes(container_name)

    def _start_and_poll_tunnel(self, container_name: str, tunnel_cmd: str,
                               log_file: str, debug: bool = False) -> dict:
        """Start a detached tunnel and poll the log for startup confirmation.

        Returns:
            Dict with 'status' key: 'running', 'auth_required', or 'starting'.
        """
        # Kill any stale tunnel processes and clear the log before starting
        self._kill_tunnel_processes(container_name)
        subprocess.run(
            ['docker', 'exec', container_name, '/bin/sh', '-c', f'> {log_file}'],
            capture_output=True
        )
        time.sleep(1)

        subprocess.run(
            ['docker', 'exec', '-d', container_name,
             '/bin/sh', '-c', f'{tunnel_cmd} > {log_file} 2>&1'],
            check=True
        )

        for i in range(15):
            time.sleep(1)
            result = subprocess.run(
                ['docker', 'exec', container_name, 'cat', log_file],
                capture_output=True, text=True
            )
            output = result.stdout

            if 'Open this link' in output or 'vscode.dev/tunnel' in output:
                return {'status': 'running'}

            if 'log in' in output.lower() or 'device' in output.lower() or 'invalid' in output.lower():
                self._kill_tunnel_processes(container_name)
                return {'status': 'auth_required'}

            if debug and output.strip():
                console.print(f"[dim]Log ({i+1}s): {output.strip()[-100:]}[/dim]")

        # Timeout
        result = subprocess.run(
            ['docker', 'exec', container_name, 'cat', log_file],
            capture_output=True, text=True
        )
        return {'status': 'starting', 'log': result.stdout.strip()}

    def get_tunnel_info(self, dev_name: str, workspace_dir: Path, debug: bool = False,
                        live: bool = False, extra_env: Optional[Dict[str, str]] = None) -> dict:
        """Get tunnel connection info (names, paths) without starting anything.

        Returns:
            Dict with container_name, tunnel_name, container_workspace_dir,
            vscode_cmd, web_url.
        """
        container_name, container_workspace_dir = self._prepare_container_exec(
            dev_name, workspace_dir, debug=debug, live=live, extra_env=extra_env, reuse_existing=True
        )
        tunnel_name = self._get_tunnel_name(dev_name)
        return {
            'container_name': container_name,
            'tunnel_name': tunnel_name,
            'container_workspace_dir': container_workspace_dir,
            'vscode_cmd': f"code --remote tunnel+{tunnel_name} {container_workspace_dir}",
            'web_url': f"https://vscode.dev/tunnel/{tunnel_name}{container_workspace_dir}",
        }

    def tunnel_auth(self, dev_name: str, workspace_dir: Path, debug: bool = False, live: bool = False, extra_env: Optional[Dict[str, str]] = None) -> None:
        """Authenticate VS Code tunnel (interactive CLI, per-container setup).

        Args:
            dev_name: Development environment name
            workspace_dir: Workspace directory path
            debug: Show debug output for devcontainer operations
            live: Whether the container is in live mode
            extra_env: Additional environment variables to pass to container

        Raises:
            ContainerError: If authentication fails
        """
        try:
            info = self.get_tunnel_info(dev_name, workspace_dir, debug=debug, live=live, extra_env=extra_env)

            console.print("🔐 Setting up VS Code tunnel authentication...")
            console.print(f"   Container: {info['container_name']}")
            console.print("")

            if self._run_tunnel_auth(info['container_name'], debug=debug):
                console.print("")
                console.print(f"   Start a tunnel:  devs tunnel {dev_name}")
                console.print(f"   Then connect:    {info['vscode_cmd']}")

        except (DockerError, subprocess.SubprocessError) as e:
            raise ContainerError(f"Failed to authenticate tunnel in {dev_name}: {e}")

    def start_tunnel(self, dev_name: str, workspace_dir: Path, debug: bool = False, live: bool = False, extra_env: Optional[Dict[str, str]] = None) -> None:
        """Start a VS Code tunnel in the background (CLI version with interactive auth).

        If authentication is needed, prompts interactively then retries.

        Args:
            dev_name: Development environment name
            workspace_dir: Workspace directory path
            debug: Show debug output for devcontainer operations
            live: Whether the container is in live mode
            extra_env: Additional environment variables to pass to container

        Raises:
            ContainerError: If tunnel startup fails
        """
        try:
            info = self.get_tunnel_info(dev_name, workspace_dir, debug=debug, live=live, extra_env=extra_env)
            container_name = info['container_name']
            tunnel_name = info['tunnel_name']
            log_file = '/tmp/vscode-tunnel.log'
            tunnel_cmd = f'/usr/local/bin/code tunnel --accept-server-license-terms --name {tunnel_name}'

            console.print(f"[bold cyan]Starting VS Code tunnel for: {dev_name}[/bold cyan]")
            console.print(f"   Container: {container_name}")
            console.print(f"   Tunnel name: {tunnel_name}")
            console.print("")

            result = self._start_and_poll_tunnel(container_name, tunnel_cmd, log_file, debug=debug)

            if result['status'] == 'running':
                console.print(f"[bold green]Tunnel running![/bold green]")
                console.print("")
                console.print("[bold]Connect:[/bold]")
                console.print(f"   Desktop:  {info['vscode_cmd']}")
                console.print(f"   Browser:  {info['web_url']}")
                console.print("")
                console.print(f"[dim]Use 'devs tunnel {dev_name} --status' to check status[/dim]")
                console.print(f"[dim]Use 'devs tunnel {dev_name} --kill' to stop[/dim]")
            elif result['status'] == 'auth_required':
                console.print("[yellow]Authentication required. Starting login...[/yellow]")
                console.print("")
                if not self._run_tunnel_auth(container_name, debug=debug):
                    return
                console.print("")
                console.print("[dim]Restarting tunnel...[/dim]")
                console.print("")
                retry = self._start_and_poll_tunnel(container_name, tunnel_cmd, log_file, debug=debug)
                if retry['status'] == 'running':
                    console.print(f"[bold green]Tunnel running![/bold green]")
                    console.print("")
                    console.print("[bold]Connect:[/bold]")
                    console.print(f"   Desktop:  {info['vscode_cmd']}")
                    console.print(f"   Browser:  {info['web_url']}")
                    console.print("")
                    console.print(f"[dim]Use 'devs tunnel {dev_name} --status' to check status[/dim]")
                    console.print(f"[dim]Use 'devs tunnel {dev_name} --kill' to stop[/dim]")
                else:
                    log = retry.get('log', '')
                    if log:
                        console.print("[yellow]Tunnel may still be starting. Log output:[/yellow]")
                        console.print(log)
                    console.print(f"   devs tunnel {dev_name} --status")
            else:
                log = result.get('log', '')
                if log:
                    console.print("[yellow]Tunnel may still be starting. Log output:[/yellow]")
                    console.print(log)
                else:
                    console.print("[yellow]Tunnel started but no output yet. Check status with:[/yellow]")
                console.print(f"   devs tunnel {dev_name} --status")

        except (DockerError, subprocess.SubprocessError) as e:
            raise ContainerError(f"Failed to start tunnel in {dev_name}: {e}")

    def get_tunnel_status(self, dev_name: str, workspace_dir: Path, debug: bool = False, live: bool = False, extra_env: Optional[Dict[str, str]] = None) -> tuple[bool, str]:
        """Get VS Code tunnel status, formatted for CLI display.

        Returns:
            Tuple of (is_running, formatted_status_message)
        """
        data = self.get_tunnel_status_data(dev_name, workspace_dir, debug=debug, live=live, extra_env=extra_env)
        return data.get('running', False), self._format_tunnel_status(data)

    def get_tunnel_status_data(self, dev_name: str, workspace_dir: Path, debug: bool = False,
                               live: bool = False, extra_env: Optional[Dict[str, str]] = None) -> dict:
        """Get VS Code tunnel status as structured data.

        Returns:
            Dict with running, tunnel_name, web_url, vscode_cmd, raw_status, auth_info.

        Raises:
            ContainerError: If status check fails
        """
        try:
            info = self.get_tunnel_info(dev_name, workspace_dir, debug=debug, live=live, extra_env=extra_env)
            container_name = info['container_name']

            cmd = ['docker', 'exec', container_name,
                   '/usr/local/bin/code', 'tunnel', 'status']
            if debug:
                console.print(f"[dim]Running: {' '.join(cmd)}[/dim]")

            result = subprocess.run(cmd, capture_output=True, text=True)

            # Get auth info
            user_result = subprocess.run(
                ['docker', 'exec', container_name,
                 '/usr/local/bin/code', 'tunnel', 'user', 'show'],
                capture_output=True, text=True
            )
            auth_info = user_result.stdout.strip() if user_result.returncode == 0 else None

            import json
            raw_status = {}
            if result.returncode == 0:
                try:
                    raw_status = json.loads(result.stdout.strip())
                except json.JSONDecodeError:
                    pass

            tunnel_data = raw_status.get('tunnel') or {}
            is_running = result.returncode == 0 and tunnel_data.get('tunnel') == 'Connected'

            return {
                'running': is_running,
                'tunnel_name': info['tunnel_name'],
                'web_url': info['web_url'] if is_running else None,
                'vscode_cmd': info['vscode_cmd'] if is_running else None,
                'auth_info': auth_info,
                'raw_status': raw_status,
                'container_name': container_name,
            }

        except (DockerError, subprocess.SubprocessError) as e:
            raise ContainerError(f"Failed to get tunnel status in {dev_name}: {e}")

    def _format_tunnel_status(self, data: dict) -> str:
        """Format tunnel status data into human-readable CLI output."""
        raw_status = data.get('raw_status', {})
        tunnel = raw_status.get('tunnel')
        auth_info = data.get('auth_info')

        if not tunnel:
            lines = ["[dim]● No tunnel running[/dim]"]
            if auth_info:
                lines.append(f"   Auth: {auth_info}")
            return "\n".join(lines)

        name = tunnel.get("name") or "unknown"
        state = tunnel.get("tunnel", "Unknown")
        started_at = tunnel.get("started_at")
        connected_at = tunnel.get("last_connected_at")
        disconnected_at = tunnel.get("last_disconnected_at")
        fail_reason = tunnel.get("last_fail_reason")

        lines = []

        if state == "Connected":
            lines.append(f"[bold green]● Connected[/bold green]  ({name})")
        elif state == "Disconnected":
            lines.append(f"[bold red]● Disconnected[/bold red]  ({name})")
        else:
            lines.append(f"[bold yellow]● {state}[/bold yellow]  ({name})")

        if started_at:
            lines.append(f"   Started:      {self._format_timestamp(started_at)}")
        if connected_at:
            lines.append(f"   Connected:    {self._format_timestamp(connected_at)}")
        if disconnected_at:
            lines.append(f"   Disconnected: {self._format_timestamp(disconnected_at)}")
        if fail_reason:
            lines.append(f"   Fail reason:  {fail_reason}")
        if auth_info:
            lines.append(f"   Auth:         {auth_info}")

        if state == "Connected" and data.get('vscode_cmd'):
            lines.append("")
            lines.append("[bold]Connect:[/bold]")
            lines.append(f"   Desktop:  {data['vscode_cmd']}")
            lines.append(f"   Browser:  {data['web_url']}")

        return "\n".join(lines)

    @staticmethod
    def _format_timestamp(ts: str) -> str:
        """Format an ISO timestamp into a friendly local time string."""
        from datetime import datetime
        try:
            if "." in ts:
                base, frac = ts.split(".")
                frac = frac.rstrip("Z")[:6]
                ts = f"{base}.{frac}Z"
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            local_dt = dt.astimezone()
            return local_dt.strftime("%H:%M:%S %Z")
        except (ValueError, TypeError):
            return ts

    def kill_tunnel(self, dev_name: str, workspace_dir: Path, debug: bool = False, live: bool = False, extra_env: Optional[Dict[str, str]] = None) -> bool:
        """Kill a running VS Code tunnel in the container.

        Returns:
            True if tunnel was killed successfully

        Raises:
            ContainerError: If tunnel kill fails
        """
        try:
            info = self.get_tunnel_info(dev_name, workspace_dir, debug=debug, live=live, extra_env=extra_env)
            container_name = info['container_name']

            if debug:
                console.print(f"[dim]Killing tunnel processes in {container_name}[/dim]")

            self._kill_tunnel_processes(container_name)
            console.print(f"   Tunnel killed in: {dev_name}")
            return True

        except (DockerError, subprocess.SubprocessError) as e:
            raise ContainerError(f"Failed to kill tunnel in {dev_name}: {e}")