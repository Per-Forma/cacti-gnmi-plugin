"""Acceptance must reject broken artifacts before touching a Cacti instance."""

import importlib.util
import io
from pathlib import Path
import tarfile

import pytest

SPEC = importlib.util.spec_from_file_location(
    'package_verifier', Path(__file__).parent / 'integration/package/verify_archive.py')
verifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verifier)


def make_archive(tmp_path, files, extra=None):
    archive = tmp_path / 'package.tar.gz'
    entries = dict(files)
    entries['CHECKSUMS.txt'] = ''.join(
        verifier.hashlib.sha256(data).hexdigest() + '  ./' + name + '\n'
        for name, data in files.items()).encode()
    with tarfile.open(archive, 'w:gz') as tar:
        for name, data in entries.items():
            member = tarfile.TarInfo('package/' + name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        if extra:
            tar.addfile(extra)
    checksum = tmp_path / 'package.tar.gz.sha256'
    checksum.write_text(verifier.digest(archive) + '  package.tar.gz\n')
    return archive, checksum


def test_rejects_corrupt_archive_before_extraction(tmp_path):
    archive, checksum = make_archive(tmp_path, {'a': b'content'})
    archive.write_bytes(archive.read_bytes() + b'corrupt')
    with pytest.raises(ValueError, match='Archive checksum'):
        verifier.verify(archive, checksum, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('name,kind', [('../escape', tarfile.REGTYPE),
                                      ('package/link', tarfile.SYMTYPE)])
def test_rejects_unsafe_members(tmp_path, name, kind):
    member = tarfile.TarInfo(name)
    member.type = kind
    member.linkname = '/etc/passwd' if kind == tarfile.SYMTYPE else ''
    archive, checksum = make_archive(tmp_path, {'a': b'content'}, member)
    with pytest.raises(ValueError, match='Unsafe'):
        verifier.verify(archive, checksum, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_rejects_missing_runtime_file(tmp_path):
    archive, checksum = make_archive(tmp_path, {'MANIFEST.md': b'manifest'})
    with pytest.raises(ValueError, match='Missing required'):
        verifier.verify(archive, checksum, tmp_path / 'out')


def test_rejects_unlisted_file(tmp_path):
    extra = tarfile.TarInfo('package/unlisted.php')
    archive, checksum = make_archive(tmp_path, {'a': b'content'}, extra)
    with pytest.raises(ValueError, match='Internal checksum'):
        verifier.verify(archive, checksum, tmp_path / 'out')


def complete_files():
    names = ('MANIFEST.md', 'RELEASE_NOTES.md', 'gnmi/INFO', 'gnmi/setup.php',
             'gnmi/ajax_handler.php', 'gnmi/include/subscription_actions.php',
             'gnmi/scripts/gnmi_queue.py', 'gnmi/scripts/gnmi_queue_delivery.py',
             'gnmi/scripts/gnmi_queue_preflight.php', 'gnmi/include/queue_profiles.php',
             'gnmi/include/queue.php', 'gnmi/include/queue_delivery.php', 'gnmi/include/queue_status.php',
             'gnmi/scripts/requirements.txt', 'gnmi/scripts/gnmi_daemon.py',
             'gnmi/scripts/gnmi_database_config.php', 'gnmi/include/database_config.php',
             'gnmi/include/poller_bridge.php', 'docs/install.md', 'gnmi/docs/install.md')
    return {name: b'fixture' for name in names}


def test_release_copy_lists_include_log_sink():
    for relative in ('deployment/package_beta.sh', 'deploy_plugin.sh'):
        text = Path(relative).read_text()
        assert 'gnmi_log_sink.py' in text, relative


def test_accepts_complete_package(tmp_path):
    archive, checksum = make_archive(tmp_path, complete_files())
    root = verifier.verify(archive, checksum, tmp_path / 'out')
    assert (root / 'gnmi/ajax_handler.php').read_bytes() == b'fixture'


def test_rejects_different_installation_instructions(tmp_path):
    files = complete_files()
    files['gnmi/docs/install.md'] = b'stale instructions'
    archive, checksum = make_archive(tmp_path, files)
    with pytest.raises(ValueError, match='guide copies differ'):
        verifier.verify(archive, checksum, tmp_path / 'out')


@pytest.mark.parametrize('name', ['BETA_TEST_READINESS_PLAN.md',
    'ITEM_1_DASHBOARD_ACCESS_SPEC.md', 'ITEM_2_POLLER_BRIDGE_DATABASE_SPEC.md',
    'ITEM_3_RELEASE_INSTALLATION_SPEC.md', 'ITEM_4_DAEMON_LOG_RETENTION_SPEC.md'])
def test_rejects_checksummed_local_planning_material(tmp_path, name):
    files = complete_files()
    files['gnmi/' + name] = b'local planning material'
    archive, checksum = make_archive(tmp_path, files)
    with pytest.raises(ValueError, match='Local planning file'):
        verifier.verify(archive, checksum, tmp_path / 'out')
