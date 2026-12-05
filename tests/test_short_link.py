"""photos.app.goo.gl short links in single-album mode (quick-261205-9oc).

A short link carries no album id and pushframe does not follow its redirect.
The single-album verbs (google-album, google-sync without --pair/--all,
schedule add) refuse it with a remedy before any network call; --pair/--all
runs behave as before. Offline: every seam is faked, every test runs in
tmp_path (google-album adds a logs/ sink in the working directory).
"""
import pytest

from pushframe import pairs as pairs_mod
from pushframe.utils import settings

GOO_TOKEN = 'AbCdEf12345'
GOO = f'https://photos.app.goo.gl/{GOO_TOKEN}'
FULL_LINK = ('https://photos.google.com/share/AF1Qip' + 'x' * 30
             + '?key=SYNTHKEY')


class _Reached(Exception):
    """The run got as far as the album listing."""


def _reached():
    raise _Reached()


def _never_listed():
    raise AssertionError('the album listing must not be reached')


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def cfg_path(tmp_path, monkeypatch):
    path = tmp_path / 'config.json'
    monkeypatch.setattr(settings, 'CONFIG_PATH', path)
    monkeypatch.setattr(pairs_mod, 'pair_state_paths',
                        lambda name: (tmp_path / 'pairs' / name
                                      / 'google-manifest.json',
                                      tmp_path / 'state' / name / 'cache'))
    return path


@pytest.fixture
def systemd(tmp_path, monkeypatch):
    """(unit dir, recorded systemctl calls) over a fake systemd user session."""
    from pushframe import schedule as sch
    unit_dir = tmp_path / 'systemd' / 'user'
    unit_dir.mkdir(parents=True)
    calls = []

    def run_systemctl(*args):
        calls.append(args)
        return '', ''

    monkeypatch.setattr(sch, 'UNIT_DIR', unit_dir)
    monkeypatch.setattr(sch, 'LOG_DIR', tmp_path / 'state' / 'pushframe')
    monkeypatch.setattr(sch, 'systemd_user_session_ok', lambda: True)
    monkeypatch.setattr(sch, 'run_systemctl', run_systemctl)
    return unit_dir, calls


def _assert_remedy(text):
    assert 'photos.app.goo.gl' in text
    assert 'https://photos.google.com/share/' in text
    assert 'google-album --list' in text
    assert GOO_TOKEN not in text


def test_short_link_problem_names_the_remedy_without_echoing_the_link():
    from pushframe.cli import short_link_problem
    message = short_link_problem(GOO)
    assert message
    _assert_remedy(message)


@pytest.mark.parametrize('target', [
    None,
    'famille',
    'goo.gl trip',
    FULL_LINK,
    'AF1Qip' + 'y' * 30,
])
def test_short_link_problem_ignores_other_targets(target):
    from pushframe.cli import short_link_problem
    assert short_link_problem(target) is None


def test_google_album_refuses_a_short_link(capsys):
    from pushframe.cli import run_google_album
    assert run_google_album(GOO, session=object()) == 2
    out = capsys.readouterr().out
    assert out.startswith('google-album failed:')
    _assert_remedy(out)


def test_single_album_google_sync_refuses_a_short_link(tmp_path, capsys):
    from pushframe.gsync import run_google_sync
    rc = run_google_sync(GOO, 'Salon', session=None,
                         vault_path=tmp_path / 'missing-vault',
                         list_shared=_never_listed)
    assert rc == 2
    out = capsys.readouterr().out
    assert out.startswith('google-sync failed:')
    assert 'vault' not in out
    _assert_remedy(out)


def test_pair_mode_with_a_short_link_is_unchanged(cfg_path, capsys):
    pairs_mod.pair_add('p', album=GOO, frame='Salon')
    from pushframe.gsync import run_google_sync
    with pytest.raises(_Reached):
        run_google_sync(None, '--all', pair='p', session=object(),
                        list_shared=_reached)
    assert 'google-sync failed:' not in capsys.readouterr().out


def test_schedule_add_refuses_a_short_link_album(cfg_path, systemd, capsys):
    from pushframe import schedule as sch
    unit_dir, calls = systemd
    assert sch.schedule_add('nightly', album=GOO, frame='Salon',
                            every='1d') == 1
    out = capsys.readouterr().out
    assert out.startswith('schedule:')
    _assert_remedy(out)
    assert list(unit_dir.iterdir()) == []
    assert calls == []


def test_schedule_add_refuses_a_pair_with_a_short_link_album(cfg_path,
                                                             systemd, capsys):
    from pushframe import schedule as sch
    unit_dir, calls = systemd
    pairs_mod.pair_add('p', album=GOO, frame='Salon')
    assert sch.schedule_add('nightly', pair='p', every='1d') == 1
    out = capsys.readouterr().out
    assert out.startswith('schedule:')
    _assert_remedy(out)
    assert list(unit_dir.iterdir()) == []
    assert calls == []
