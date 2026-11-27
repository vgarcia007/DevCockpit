import pytest

from app import server


@pytest.mark.parametrize('host,port', [(None, None), ('127.0.0.2', '8765')])
def test_waitress_serves_one_app_with_shared_threads(monkeypatch, host, port):
    for name, value in [('HOST', host), ('PORT', port)]:
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(server, 'github_preflight', lambda: None)
    monkeypatch.setattr(server, 'load_config', lambda: {})
    monkeypatch.setattr(server, 'remove_legacy_credentials', lambda: None)
    apps = []
    def create_app():
        app = object()
        apps.append(app)
        return app
    monkeypatch.setattr(server, 'create_app', create_app)
    calls = []
    monkeypatch.setattr(server, 'serve', lambda *args, **kwargs: calls.append((args, kwargs)))
    server.main()
    assert len(apps) == 1
    assert calls == [((apps[0],), {'host': host or '127.0.0.1', 'port': int(port or 7777), 'threads': 4})]


def test_auth_failure_does_not_start_app_or_server(monkeypatch):
    def failed_auth():
        raise server.AccountError('Run gh auth login')
    monkeypatch.setattr(server, 'github_preflight', failed_auth)
    monkeypatch.setattr(server, 'create_app', lambda: pytest.fail('App must not start'))
    monkeypatch.setattr(server, 'serve', lambda *args, **kwargs: pytest.fail('Server must not start'))
    with pytest.raises(SystemExit, match='gh auth login'):
        server.main()


@pytest.mark.parametrize('port', ['invalid', '0', '65536'])
def test_invalid_port_fails_before_app_start(monkeypatch, port):
    monkeypatch.setenv('PORT', port)
    monkeypatch.setattr(server, 'create_app', lambda: pytest.fail('App must not start'))
    with pytest.raises(SystemExit, match='Cannot start Dev-Cockpit'):
        server.main()
