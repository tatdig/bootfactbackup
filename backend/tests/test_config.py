"""Configuration parsing and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from vmbackup.config import load_config, read_secret
from vmbackup.errors import ConfigError


def test_loads_valid_config(config_path: Path):
    config = load_config(str(config_path))

    assert config.api.port == 8088
    assert config.vsphere.user == "root"
    assert config.backup.disk_mode == "all"
    assert config.nbd.mode == "userspace"
    assert config.vms.allow_unlisted_vms is True


def test_sanitized_view_never_exposes_secrets(config_path: Path):
    config = load_config(str(config_path))
    view = config.sanitized()

    assert view["endpoint_host"] == "127.0.0.1"
    assert view["repository"].endswith("repository")

    # The token, the password, the password file path and the thumbprint are all
    # implementation secrets; none may be present in the frontend-facing view.
    serialized = repr(view)
    assert "hunter2" not in serialized
    assert "esxi.pass" not in serialized
    assert "token" not in serialized.lower()
    assert "thumbprint" not in serialized.lower()


def test_missing_file_raises(tmp_path: Path):
    with pytest.raises(ConfigError) as exc:
        load_config(str(tmp_path / "nope.yaml"))
    assert "not found" in exc.value.message


def test_missing_required_section(workspace: Path):
    path = workspace / "bad.yaml"
    path.write_text("api:\n  host: 127.0.0.1\n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        load_config(str(path))
    assert "thumbprint" not in exc.value.message
    # vsphere became optional (a manager of other sites only, 2026-10-22):
    # storage is the first section a manager cannot do without.
    assert "storage" in exc.value.message


def test_invalid_nbd_mode(workspace: Path, config_path: Path):
    text = config_path.read_text(encoding="utf-8").replace('mode: "userspace"', 'mode: "magic"')
    config_path.write_text(text, encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        load_config(str(config_path))
    assert "nbd.mode" in exc.value.message


def test_thumbprint_must_be_40_hex_characters(workspace: Path, config_path: Path):
    text = config_path.read_text(encoding="utf-8").replace('thumbprint: ""', 'thumbprint: "AA:BB"')
    config_path.write_text(text, encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        load_config(str(config_path))
    assert "40-hex" in exc.value.message


def test_accepts_colon_separated_thumbprint(workspace: Path, config_path: Path):
    value = ":".join(["AB"] * 20)
    text = config_path.read_text(encoding="utf-8").replace('thumbprint: ""', f'thumbprint: "{value}"')
    config_path.write_text(text, encoding="utf-8")

    config = load_config(str(config_path))
    assert config.vsphere.thumbprint == value


def test_staging_and_repository_must_differ(workspace: Path, config_path: Path):
    text = config_path.read_text(encoding="utf-8")
    text = text.replace(f'repository: "{workspace / "repository"}"', f'repository: "{workspace / "staging"}"')
    config_path.write_text(text, encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        load_config(str(config_path))
    assert "must differ" in exc.value.message


def test_read_secret_rejects_empty_file(workspace: Path):
    path = workspace / "empty.secret"
    path.write_text("   \n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        read_secret(str(path), what="Test secret")
    assert "empty" in exc.value.message


def test_read_secret_strips_whitespace(workspace: Path):
    path = workspace / "secret"
    path.write_text("  s3cret\n", encoding="utf-8")

    assert read_secret(str(path), what="Test secret") == "s3cret"


# ---------------------------------------------------------------------------
# vSphere endpoint configuration (vCenter vs standalone host)
# ---------------------------------------------------------------------------


def test_defaults_to_auto_detection(config_path: Path):
    config = load_config(str(config_path))

    # "auto" accepts either a vCenter or a host, so an existing installation
    # keeps working without the operator having to say which it is.
    assert config.vsphere.kind == "auto"
    assert config.vsphere.datacenter == ""


def test_legacy_esxi_section_is_still_accepted(workspace: Path, config_path: Path):
    text = config_path.read_text(encoding="utf-8").replace("vsphere:", "esxi:", 1)
    config_path.write_text(text, encoding="utf-8")

    config = load_config(str(config_path))

    assert config.vsphere.user == "root"


def test_supplying_both_sections_is_rejected(workspace: Path, config_path: Path):
    text = config_path.read_text(encoding="utf-8")
    # Duplicate the section under the legacy name: the file now has both.
    text += '\nesxi:\n  host: "1.2.3.4"\n  user: "root"\n  password_file: "/tmp/x"\n'
    config_path.write_text(text, encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        load_config(str(config_path))
    assert "legacy alias" in exc.value.message


def test_endpoint_kind_can_be_asserted(workspace: Path, config_path: Path):
    text = config_path.read_text(encoding="utf-8").replace(
        'thumbprint: ""', 'thumbprint: ""\n  kind: "vcenter"\n  datacenter: "DC-Prod"'
    )
    config_path.write_text(text, encoding="utf-8")

    config = load_config(str(config_path))

    assert config.vsphere.kind == "vcenter"
    assert config.vsphere.datacenter == "DC-Prod"


def test_invalid_endpoint_kind_is_rejected(workspace: Path, config_path: Path):
    text = config_path.read_text(encoding="utf-8").replace(
        'thumbprint: ""', 'thumbprint: ""\n  kind: "hyperv"'
    )
    config_path.write_text(text, encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        load_config(str(config_path))
    assert "vsphere.kind" in exc.value.message


def test_sanitized_view_exposes_kind_but_never_the_thumbprint(config_path: Path):
    config = load_config(str(config_path))
    view = config.sanitized()

    assert view["endpoint_kind"] == "auto"
    assert view["endpoint_host"] == "127.0.0.1"
    assert view["endpoint_port"] == 1  # the test config uses port 1
    assert "thumbprint" not in repr(view).lower()
    assert "password" not in repr(view).lower()


# ---------------------------------------------------------------------------
# Notification configuration
# ---------------------------------------------------------------------------
#
# Every check here exists because the alternative is an appliance that believes
# it is alerting somebody. A notification system that fails silently is worse
# than none: it removes the reason to go and look.


def with_notify(config_path: Path, body: str) -> Path:
    """Append a notify section to the fixture config and return the path."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n" + body, encoding="utf-8"
    )
    return config_path


def test_notifications_are_off_by_default(config_path: Path):
    config = load_config(str(config_path))

    assert config.notify.enabled is False
    assert config.notify.transports() == []
    assert config.notify.usable() is False
    # A digest with nowhere to go is a misconfiguration, not a silent no-op.
    assert config.notify.digest.enabled is False


def test_a_usable_webhook_is_parsed(config_path: Path):
    config = load_config(
        str(
            with_notify(
                config_path,
                """
notify:
  enabled: true
  webhook:
    enabled: true
    url: "https://hooks.example.invalid/services/abc"
    headers:
      Authorization: "Bearer token"
""",
            )
        )
    )

    assert config.notify.usable() is True
    assert config.notify.transports() == ["webhook"]
    assert config.notify.webhook.headers["Authorization"] == "Bearer token"


def test_smtp_recipients_accept_a_comma_separated_string(config_path: Path):
    """`to: a@x, b@y` is a natural thing to write and used to be read per char."""
    config = load_config(
        str(
            with_notify(
                config_path,
                """
notify:
  enabled: true
  smtp:
    enabled: true
    host: "relay.example.invalid"
    from: "vmbackup@example.invalid"
    to: "ops@example.invalid, oncall@example.invalid"
""",
            )
        )
    )

    assert config.notify.smtp.recipients == (
        "ops@example.invalid",
        "oncall@example.invalid",
    )


def test_enabled_without_a_transport_is_rejected(config_path: Path):
    """Otherwise the appliance looks configured and sends nothing."""
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(with_notify(config_path, "\nnotify:\n  enabled: true\n"))
        )

    assert "no transport is enabled" in str(excinfo.value)


def test_a_digest_with_no_transport_is_rejected(config_path: Path):
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_notify(
                    config_path,
                    "\nnotify:\n  digest:\n    enabled: true\n",
                )
            )
        )

    assert "digest" in str(excinfo.value)


def test_smtp_without_a_sender_is_rejected(config_path: Path):
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_notify(
                    config_path,
                    """
notify:
  enabled: true
  smtp:
    enabled: true
    host: "relay.example.invalid"
    to: ["ops@example.invalid"]
""",
                )
            )
        )

    assert "notify.smtp.from" in str(excinfo.value)


def test_smtp_without_recipients_is_rejected(config_path: Path):
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_notify(
                    config_path,
                    """
notify:
  enabled: true
  smtp:
    enabled: true
    host: "relay.example.invalid"
    from: "vmbackup@example.invalid"
""",
                )
            )
        )

    assert "at least one recipient" in str(excinfo.value)


def test_starttls_and_implicit_tls_together_are_rejected(config_path: Path):
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_notify(
                    config_path,
                    """
notify:
  enabled: true
  smtp:
    enabled: true
    host: "relay.example.invalid"
    from: "vmbackup@example.invalid"
    to: ["ops@example.invalid"]
    starttls: true
    implicit_tls: true
""",
                )
            )
        )

    assert "mutually exclusive" in str(excinfo.value)


def test_a_user_without_a_password_file_is_rejected(config_path: Path):
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_notify(
                    config_path,
                    """
notify:
  enabled: true
  smtp:
    enabled: true
    host: "relay.example.invalid"
    user: "vmbackup"
    from: "vmbackup@example.invalid"
    to: ["ops@example.invalid"]
""",
                )
            )
        )

    assert "password_file" in str(excinfo.value)


def test_a_missing_webhook_url_file_is_rejected_at_load_time(config_path: Path):
    """Not at the first failure, when a notification is already overdue."""
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_notify(
                    config_path,
                    """
notify:
  enabled: true
  webhook:
    enabled: true
    url_file: "/nonexistent/webhook.url"
""",
                )
            )
        )

    assert "does not exist" in str(excinfo.value)


def test_an_invalid_digest_time_is_rejected(config_path: Path):
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_notify(
                    config_path,
                    """
notify:
  enabled: true
  webhook:
    enabled: true
    url: "https://hooks.example.invalid/x"
  digest:
    enabled: true
    time_of_day: "7pm"
""",
                )
            )
        )

    assert "time_of_day" in str(excinfo.value)


def test_the_smtp_password_is_read_from_a_file(config_path: Path, tmp_path: Path):
    secret = config_path.parent / "smtp.pass"
    secret.write_text("hunter2\n", encoding="utf-8")
    secret.chmod(0o600)

    config = load_config(
        str(
            with_notify(
                config_path,
                f"""
notify:
  enabled: true
  smtp:
    enabled: true
    host: "relay.example.invalid"
    user: "vmbackup"
    password_file: "{secret}"
    from: "vmbackup@example.invalid"
    to: ["ops@example.invalid"]
""",
            )
        )
    )

    assert config.notify.smtp_password() == "hunter2"


def test_the_webhook_url_can_come_from_a_file(config_path: Path):
    """So a token-bearing URL stays out of config.yaml."""
    secret = config_path.parent / "webhook.url"
    secret.write_text("https://hooks.example.invalid/T0KEN\n", encoding="utf-8")
    secret.chmod(0o600)

    config = load_config(
        str(
            with_notify(
                config_path,
                f"""
notify:
  enabled: true
  webhook:
    enabled: true
    url_file: "{secret}"
""",
            )
        )
    )

    assert config.notify.webhook_url() == "https://hooks.example.invalid/T0KEN"


def test_the_shipped_example_is_valid_and_bounds_retention():
    """The example is what a new install starts from, so it has to parse.

    Two failure modes are worth catching here. Invalid YAML in the example
    breaks every new install at the first start, and the retention default is a
    decision rather than a detail: it is what decides whether a fresh appliance
    bounds its repository or grows until somebody notices. Both are pinned so
    neither can change by accident.

    Read as text and parsed with the same loader the application uses, rather
    than through ``load_config``: the template deliberately points at the real
    appliance's secret files, and a test that needed those would only pass on
    the machine they live on.
    """
    import yaml

    example = Path(__file__).resolve().parents[2] / "deploy" / "config.yaml.example"
    parsed = yaml.safe_load(example.read_text(encoding="utf-8"))

    assert parsed["backup"]["retention_keep_last"] == 2
    # The example is copied verbatim into /etc/vmbackup/config.yaml by
    # deploy/install.sh, so the keys the loader insists on have to be there.
    for section in ("api", "vsphere", "storage", "backup", "nbd"):
        assert section in parsed, f"the example no longer describes {section}"

    # Boot checking is shipped switched off, and it must stay off. The
    # check writes a full copy of the chain, so an example that named a
    # datastore would turn the feature on for every new install — spending
    # somebody's scratch space because they copied a file.
    assert parsed["bootcheck"]["datastore"] == ""
    assert parsed["bootcheck"]["keep_on_failure"] is True


def with_sites(config_path: Path, body: str) -> Path:
    """Append a sites section to the fixture config and return the path."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n" + body, encoding="utf-8"
    )
    return config_path


def test_no_sites_configured_is_the_normal_case(config_path: Path):
    """The design is that a site pushes; fetching is the exception."""
    config = load_config(str(config_path))

    assert config.sites == {}


def test_a_site_to_fetch_from_is_parsed_by_name(config_path: Path):
    config = load_config(
        str(
            with_sites(
                config_path,
                """
sites:
  ACME-DESK:
    host: "203.0.113.198"
    user: "admin"
    report_path: "/var/lib/vmbackup/report.json"
    timeout_seconds: 20
""",
            )
        )
    )

    site = config.sites["ACME-DESK"]
    assert site.name == "ACME-DESK"
    assert site.host == "203.0.113.198"
    assert site.user == "admin"
    assert site.report_path == "/var/lib/vmbackup/report.json"
    assert site.timeout_seconds == 20
    # Defaults an operator should not have to write out.
    assert site.port == 22
    assert site.id_file == "/etc/vmbackup/site-fetch.key"


def test_a_site_name_that_is_not_a_name_is_refused(config_path: Path):
    """The name keys a stored report and appears in a URL path.

    A space or a slash here would reach the `sites` table and the report
    endpoint, so it is refused at load time with a reason rather than at the
    first fetch.
    """
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_sites(
                    config_path,
                    """
sites:
  "ACME DESK/../etc":
    host: "10.0.0.1"
    user: "admin"
""",
                )
            )
        )

    assert "not a usable site name" in str(excinfo.value)


def test_a_site_without_a_host_or_user_is_refused(config_path: Path):
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(with_sites(config_path, "\nsites:\n  ACME-DESK:\n    host: \"10.0.0.1\"\n"))
        )

    assert "sites.ACME-DESK.user" in str(excinfo.value)


def test_a_site_report_path_must_be_absolute(config_path: Path):
    """It is passed to a shell on the far end; a relative path reads from $HOME."""
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_sites(
                    config_path,
                    """
sites:
  ACME-DESK:
    host: "10.0.0.1"
    user: "admin"
    report_path: "../somewhere/report.json"
""",
                )
            )
        )

    assert "must be an absolute path" in str(excinfo.value)


def test_a_site_timeout_of_zero_is_refused(config_path: Path):
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            str(
                with_sites(
                    config_path,
                    """
sites:
  ACME-DESK:
    host: "10.0.0.1"
    user: "admin"
    timeout_seconds: 0
""",
                )
            )
        )

    assert "timeout_seconds" in str(excinfo.value)


def test_the_example_shows_how_to_configure_a_site():
    """The example carries the block commented out, so it cannot turn fetching on.

    A live `sites:` entry in the example would make every new install dial an
    address that does not exist here; the commented block is what an operator
    copies.
    """
    import yaml

    example = Path(__file__).resolve().parents[2] / "deploy" / "config.yaml.example"
    text = example.read_text(encoding="utf-8")
    parsed = yaml.safe_load(text)

    assert "sites" not in parsed, "the example must ship with fetching switched off"
    assert "# sites:" in text
    assert "site-fetch.key" in text
