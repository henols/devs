"""Comprehensive tests for ContainerManager class."""
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch, PropertyMock

import pytest

from devs_common.core.container import ContainerManager, ContainerInfo
from devs_common.core.project import Project
from devs_common.exceptions import ContainerError, DockerError
from tests.conftest import MockContainer


class TestContainerManager:
    """Test suite for ContainerManager class."""

    def test_init(self, mock_project):
        """Test ContainerManager initialization."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0, stdout="@devcontainers/cli 0.70.0")

                manager = ContainerManager(mock_project)
                assert manager.project == mock_project
                assert manager.docker is not None

    def test_init_docker_not_available(self, mock_project):
        """Test ContainerManager initialization when Docker is not available."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            from docker.errors import DockerException
            mock_docker.from_env.side_effect = DockerException("Docker not found")

            with pytest.raises(DockerError) as exc_info:
                ContainerManager(mock_project)

            assert "Failed to connect to Docker" in str(exc_info.value)

    def test_get_container_info(self, mock_project):
        """Test _get_container_info method."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)

                manager = ContainerManager(mock_project)
                info = manager._get_container_info("alice")

                assert "container_name" in info
                assert "workspace_name" in info
                assert "container_workspace_dir" in info
                assert "alice" in info["container_name"]

    def test_get_project_labels(self, mock_project):
        """Test _get_project_labels method."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)

                manager = ContainerManager(mock_project)
                labels = manager._get_project_labels("alice")

                assert "devs.project" in labels
                assert "devs.dev" in labels
                assert labels["devs.dev"] == "alice"

    def test_get_project_labels_live_mode(self, mock_project):
        """Test _get_project_labels with live mode."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)

                manager = ContainerManager(mock_project)
                labels = manager._get_project_labels("alice", live=True)

                assert labels.get("devs.live") == "true"

    def test_list_containers(self, mock_project):
        """Test listing containers for current project."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)

                manager = ContainerManager(mock_project)

                # Mock find_containers_by_labels to return test containers
                manager.docker.find_containers_by_labels = MagicMock(return_value=[
                    {
                        'name': 'dev-test-org-test-repo-alice',
                        'id': 'abc123',
                        'status': 'running',
                        'labels': {'devs.project': 'test-org-test-repo', 'devs.dev': 'alice'},
                        'created': '2025-01-01T00:00:00.000000Z'
                    },
                    {
                        'name': 'dev-test-org-test-repo-bob',
                        'id': 'def456',
                        'status': 'running',
                        'labels': {'devs.project': 'test-org-test-repo', 'devs.dev': 'bob'},
                        'created': '2025-01-01T00:00:00.000000Z'
                    }
                ])

                containers = manager.list_containers()

                assert len(containers) == 2
                assert all(isinstance(c, ContainerInfo) for c in containers)
                assert {c.dev_name for c in containers} == {"alice", "bob"}

    def test_list_all_containers(self):
        """Test listing all devs-managed containers across all projects."""
        with patch('devs_common.core.container.DockerClient') as mock_docker_client_class:
            mock_docker_instance = MagicMock()
            mock_docker_client_class.return_value = mock_docker_instance

            mock_docker_instance.find_containers_by_labels.return_value = [
                {
                    'name': 'dev-org-a-repo-a-alice',
                    'id': 'abc123',
                    'status': 'running',
                    'labels': {
                        'devs.managed': 'true',
                        'devs.project': 'org-a-repo-a',
                        'devs.dev': 'alice'
                    },
                    'created': '2025-01-01T00:00:00.000000Z'
                },
                {
                    'name': 'dev-org-b-repo-b-bob',
                    'id': 'def456',
                    'status': 'exited',
                    'labels': {
                        'devs.managed': 'true',
                        'devs.project': 'org-b-repo-b',
                        'devs.dev': 'bob'
                    },
                    'created': '2025-01-02T00:00:00.000000Z'
                },
                {
                    'name': 'dev-org-a-repo-a-charlie',
                    'id': 'ghi789',
                    'status': 'running',
                    'labels': {
                        'devs.managed': 'true',
                        'devs.project': 'org-a-repo-a',
                        'devs.dev': 'charlie'
                    },
                    'created': '2025-01-03T00:00:00.000000Z'
                },
            ]

            containers = ContainerManager.list_all_containers()

            # Verify it searched with devs.managed label
            mock_docker_instance.find_containers_by_labels.assert_called_once_with(
                {"devs.managed": "true"}
            )

            assert len(containers) == 3
            assert all(isinstance(c, ContainerInfo) for c in containers)

            # Verify sorted by project name then dev name
            assert containers[0].project_name == "org-a-repo-a"
            assert containers[0].dev_name == "alice"
            assert containers[1].project_name == "org-a-repo-a"
            assert containers[1].dev_name == "charlie"
            assert containers[2].project_name == "org-b-repo-b"
            assert containers[2].dev_name == "bob"

    def test_list_all_containers_empty(self):
        """Test listing all containers when none exist."""
        with patch('devs_common.core.container.DockerClient') as mock_docker_client_class:
            mock_docker_instance = MagicMock()
            mock_docker_client_class.return_value = mock_docker_instance
            mock_docker_instance.find_containers_by_labels.return_value = []

            containers = ContainerManager.list_all_containers()

            assert len(containers) == 0

    def test_stop_container_success(self, mock_project):
        """Test successful container stop."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)

                manager = ContainerManager(mock_project)

                # Mock find_containers_by_labels
                manager.docker.find_containers_by_labels = MagicMock(return_value=[
                    {
                        'name': 'dev-test-org-test-repo-alice',
                        'id': 'abc123',
                        'status': 'running',
                        'labels': {'devs.project': 'test-org-test-repo', 'devs.dev': 'alice'}
                    }
                ])
                manager.docker.stop_container = MagicMock()
                manager.docker.remove_container = MagicMock()

                result = manager.stop_container("alice")

                assert result is True
                manager.docker.stop_container.assert_called()
                manager.docker.remove_container.assert_called()

    def test_stop_container_not_found(self, mock_project):
        """Test stopping non-existent container."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)

                manager = ContainerManager(mock_project)

                # Mock empty container list
                manager.docker.find_containers_by_labels = MagicMock(return_value=[])

                result = manager.stop_container("alice")

                assert result is False

    def test_should_rebuild_image_no_existing(self, mock_project):
        """Test should_rebuild_image returns False when no existing container."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)

                manager = ContainerManager(mock_project)

                # Mock no existing containers
                manager.docker.find_containers_by_labels = MagicMock(return_value=[])

                project_labels = {'devs.project': 'test-org-test-repo', 'devs.dev': 'alice'}
                should_rebuild, reason = manager.should_rebuild_image("alice", project_labels)

                assert should_rebuild is False
                assert "No existing container" in reason

    def test_find_aborted_containers(self, mock_project):
        """Test finding aborted containers."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)

                manager = ContainerManager(mock_project)

                # Mock containers in failed states
                manager.docker.find_containers_by_labels = MagicMock(return_value=[
                    {
                        'name': 'dev-test-org-test-repo-alice',
                        'id': 'abc123',
                        'status': 'exited',
                        'labels': {'devs.project': 'test-org-test-repo', 'devs.dev': 'alice', 'devs.managed': 'true'},
                        'created': '2025-01-01T00:00:00.000000Z'
                    }
                ])

                aborted = manager.find_aborted_containers()

                assert len(aborted) == 1
                assert aborted[0].status == 'exited'

    def test_remove_aborted_containers(self, mock_project):
        """Test removing aborted containers."""
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True

            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)

                manager = ContainerManager(mock_project)

                # Create ContainerInfo objects for aborted containers
                aborted_containers = [
                    ContainerInfo(
                        name='dev-test-org-test-repo-alice',
                        dev_name='alice',
                        project_name='test-org-test-repo',
                        status='exited',
                        container_id='abc123'
                    )
                ]

                manager.docker.stop_container = MagicMock()
                manager.docker.remove_container = MagicMock()

                removed = manager.remove_aborted_containers(aborted_containers)

                assert removed == 1
                manager.docker.remove_container.assert_called_once()


class TestContainerInfo:
    """Test suite for ContainerInfo dataclass."""

    def test_container_info_creation(self):
        """Test ContainerInfo object creation."""
        from datetime import datetime

        info = ContainerInfo(
            name="dev-test-org-test-repo-alice",
            dev_name="alice",
            project_name="test-org-test-repo",
            status="running",
            container_id="abc123",
            created=datetime.now(),
            labels={"devs.project": "test-org-test-repo"}
        )

        assert info.name == "dev-test-org-test-repo-alice"
        assert info.dev_name == "alice"
        assert info.project_name == "test-org-test-repo"
        assert info.status == "running"
        assert info.container_id == "abc123"
        assert info.labels.get("devs.project") == "test-org-test-repo"

    def test_container_info_minimal(self):
        """Test ContainerInfo with minimal parameters."""
        info = ContainerInfo(
            name="test-container",
            dev_name="dev",
            project_name="project",
            status="running"
        )

        assert info.name == "test-container"
        assert info.container_id == ""
        assert info.created is None
        assert info.labels == {}


class TestRebuildBuildCache:
    """A rebuild for changed devcontainer files keeps the build cache; a forced one does not."""

    def _manager(self, mock_project):
        with patch('devs_common.utils.docker_client.docker') as mock_docker:
            mock_docker_instance = MagicMock()
            mock_docker.from_env.return_value = mock_docker_instance
            mock_docker_instance.ping.return_value = True
            with patch('devs_common.utils.devcontainer.subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)
                manager = ContainerManager(mock_project)
        container = {'name': 'dev-test-org-test-repo-alice', 'status': 'running', 'labels': {}}
        manager.docker.find_containers_by_labels = MagicMock(return_value=[container])
        manager.docker.stop_container = MagicMock()
        manager.docker.remove_container = MagicMock()
        manager.docker.exec_command = MagicMock(return_value=True)
        manager.devcontainer.up = MagicMock(return_value=True)
        return manager

    def _start(self, manager, tmp_path, **kwargs):
        with patch('devs_common.core.container.compute_env_config_hash', return_value='env'), \
             patch('devs_common.core.container.compute_devcontainer_hash', return_value='new'), \
             patch('devs_common.core.container.get_env_mount_path', return_value=tmp_path), \
             patch('devs_common.core.container.DevsConfigLoader.load') as mock_load:
            mock_load.return_value = Mock(host_devcontainer=False)
            assert manager.ensure_container_running('alice', tmp_path, **kwargs)
        return manager.devcontainer.up.call_args.kwargs

    def test_changed_devcontainer_uses_build_cache(self, mock_project, tmp_path):
        manager = self._manager(mock_project)
        manager.should_rebuild_image = MagicMock(return_value=(True, 'Devcontainer files changed'))

        up_kwargs = self._start(manager, tmp_path)

        assert up_kwargs['rebuild'] is False
        assert up_kwargs['remove_existing'] is True
        manager.docker.remove_container.assert_called()

    def test_force_rebuild_skips_build_cache(self, mock_project, tmp_path):
        manager = self._manager(mock_project)
        manager.should_rebuild_image = MagicMock(return_value=(False, 'Devcontainer files unchanged'))

        up_kwargs = self._start(manager, tmp_path, force_rebuild=True)

        assert up_kwargs['rebuild'] is True
