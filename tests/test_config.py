from pathlib import Path

import pytest
from pydantic import ValidationError

from shopify_spy._config import (
    DEFAULT_CONFIG_YAML,
    Config,
    ConfigError,
    OutputConfig,
    ScrapeConfig,
    create_default_config,
    find_config_file,
    load_config,
    load_config_from_file,
    read_config_file,
    validate_config,
)

# --- Config loading tests ---


def test_config_defaults():
    config = Config()
    assert config.scrape.platform == "auto"
    assert config.scrape.products is True
    assert config.scrape.collections is False
    assert config.scrape.images is False
    assert config.output.dir == Path("./output")
    assert config.network.concurrent_requests == 16
    assert config.throttle.enabled is True
    assert config.throttle.start_delay == 1.0
    assert config.throttle.min_delay == 1.0
    assert config.to_kwargs()["throttle_min_delay"] == 1.0
    assert config.throttle.image_delay == 0.25
    assert config.to_kwargs()["throttle_image_delay"] == 0.25


def test_config_file_min_delay_reaches_kwargs(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("throttle:\n  min_delay: 0.5\n")
    assert load_config_from_file(path).to_kwargs()["throttle_min_delay"] == 0.5


def test_negative_min_delay_rejected():
    with pytest.raises(ValidationError):
        Config(throttle={"min_delay": -1})


def test_config_file_image_delay_reaches_kwargs(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("throttle:\n  image_delay: 0.5\n")
    assert load_config_from_file(path).to_kwargs()["throttle_image_delay"] == 0.5


def test_negative_image_delay_rejected():
    with pytest.raises(ValidationError):
        Config(throttle={"image_delay": -1})


def test_config_file_jitter_reaches_kwargs(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("throttle:\n  jitter: 0.2\n")
    assert load_config_from_file(path).to_kwargs()["throttle_jitter"] == 0.2


@pytest.mark.parametrize("value", [-0.1, 1.1])
def test_jitter_outside_zero_to_one_rejected(value):
    with pytest.raises(ValidationError):
        Config(throttle={"jitter": value})


def test_config_images_dir():
    config = Config()
    assert config.output.images_dir == Path("./output/images")


def test_load_config_from_file(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("""
scrape:
  platform: woocommerce
  products: false
  collections: true
  images: false
output:
  dir: ./custom-output
network:
  concurrent_requests: 8
""")
    config = load_config_from_file(config_file)
    assert config.scrape.platform == "woocommerce"
    assert config.scrape.products is False
    assert config.scrape.collections is True
    assert config.scrape.images is False
    assert config.output.dir == Path("./custom-output")
    assert config.network.concurrent_requests == 8


def test_load_config_magento(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  platform: magento\n")
    config = load_config_from_file(config_file)
    assert config.scrape.platform == "magento"
    assert config.to_kwargs()["platform"] == "magento"


def test_load_config_bigcommerce(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  platform: bigcommerce\n")
    config = load_config_from_file(config_file)
    assert config.scrape.platform == "bigcommerce"
    assert config.to_kwargs()["platform"] == "bigcommerce"


def test_load_config_generic(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  platform: generic\n")
    config = load_config_from_file(config_file)
    assert config.scrape.platform == "generic"
    assert config.to_kwargs()["platform"] == "generic"


def test_load_config_squarespace(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  platform: squarespace\n")
    config = load_config_from_file(config_file)
    assert config.scrape.platform == "squarespace"
    assert config.to_kwargs()["platform"] == "squarespace"


def test_load_config_prestashop(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  platform: prestashop\n")
    config = load_config_from_file(config_file)
    assert config.scrape.platform == "prestashop"
    assert config.to_kwargs()["platform"] == "prestashop"


def test_load_config_is_utf8_whatever_the_locale(tmp_path):
    # Windows' default encoding is cp1252, and Notepad may add a byte-order mark
    config_file = tmp_path / "config.yaml"
    yaml_text = "network:\n  user_agent: Café-Bot/1.0 ☕\n"
    config_file.write_bytes(("﻿" + yaml_text).encode())
    assert load_config_from_file(config_file).network.user_agent == "Café-Bot/1.0 ☕"


def test_load_config_empty_file(tmp_path):
    config_file = tmp_path / "empty.yaml"
    config_file.write_text("")
    config = load_config_from_file(config_file)
    assert config.scrape.products is True  # default


def test_load_config_with_explicit_path(tmp_path):
    config_file = tmp_path / "my-config.yaml"
    config_file.write_text("scrape:\n  products: false")
    config = load_config(config_file)
    assert config.scrape.products is False


def test_load_config_no_file():
    config = load_config(Path("/nonexistent/path.yaml"))
    assert config.scrape.products is True  # default


def test_create_default_config(tmp_path):
    config_file = tmp_path / "new-config.yaml"
    created = create_default_config(config_file)
    assert created.exists()
    content = created.read_text()
    assert "scrape:" in content
    assert "output:" in content
    assert "network:" in content


# --- Output format tests ---


def test_output_config_default_format():
    """Default output format is jsonl."""
    config = OutputConfig()
    assert config.format == "jsonl"


def test_output_config_valid_formats():
    """All four format values are accepted."""
    for fmt in ("json", "jsonl", "csv", "xml"):
        config = OutputConfig(format=fmt)
        assert config.format == fmt


def test_output_config_invalid_format():
    """Invalid format values are rejected."""
    with pytest.raises(Exception):
        OutputConfig(format="invalid_format")


def test_load_config_with_format(tmp_path):
    """YAML with explicit format loads correctly."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text("output:\n  format: csv\n")
    config = load_config_from_file(config_file)
    assert config.output.format == "csv"


def test_load_config_with_schema(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("output:\n  schema: unified\n")
    assert load_config_from_file(config_file).output.schema_ == "unified"
    assert OutputConfig().schema_ is None
    with pytest.raises(Exception):
        OutputConfig(schema="nested")


def test_load_config_without_format(tmp_path):
    """Missing format in YAML defaults to jsonl."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text("output:\n  dir: ./data\n")
    config = load_config_from_file(config_file)
    assert config.output.format == "jsonl"


# --- Limit config tests ---


def test_scrape_config_limit_default():
    """Default limit is None (no limit)."""
    config = Config()
    assert config.scrape.limit is None


def test_scrape_config_limit_valid():
    """Positive integer limit is accepted."""
    assert ScrapeConfig(limit=1).limit == 1
    assert ScrapeConfig(limit=100).limit == 100


def test_scrape_config_limit_invalid():
    """Zero or negative limit is rejected."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ScrapeConfig(limit=0)
    with pytest.raises(ValidationError):
        ScrapeConfig(limit=-5)


def test_load_config_with_limit(tmp_path):
    """YAML with limit loads correctly."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  limit: 25\n")
    config = load_config_from_file(config_file)
    assert config.scrape.limit == 25


# --- network.proxy ---


def test_network_proxy_from_file(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("network:\n  proxy: http://cfg:1\n")
    assert load_config_from_file(path).to_kwargs()["proxy"] == "http://cfg:1"


def test_network_proxy_defaults_to_none():
    assert Config().to_kwargs()["proxy"] is None


def test_network_impersonate_from_file(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("network:\n  impersonate: safari\n")
    assert load_config_from_file(path).to_kwargs()["impersonate"] == "safari"
    assert Config().to_kwargs()["impersonate"] is None


@pytest.mark.parametrize("value", [True, False])
def test_network_impersonate_bool_is_rejected(value):
    with pytest.raises(ValidationError):
        Config(network={"impersonate": value})


def test_default_config_template_has_commented_impersonate():
    network = DEFAULT_CONFIG_YAML.split("\nnetwork:\n")[1].split("\n\n")[0]
    assert "  # impersonate: safari" in network


@pytest.mark.parametrize(
    ("yaml_text", "locs"),
    [
        ("network:\n  proxy: ftp://u:secret@h:1\n", {("network", "proxy")}),  # kingfisher:ignore
        (
            "network:\n  proxy: ftp://u:secret@h:1\n  timeout: -1\n",  # kingfisher:ignore
            {("network", "proxy"), ("network", "timeout")},
        ),
        ("network:\n  - ftp://u:secret@h:1\n", {("network",)}),  # kingfisher:ignore
    ],
)
def test_bad_network_proxy_error_hides_credentials(tmp_path, yaml_text, locs):
    path = tmp_path / "config.yaml"
    path.write_text(yaml_text)
    with pytest.raises(ValidationError) as info:
        load_config_from_file(path)
    exc = info.value
    assert "secret" not in str(exc)
    assert "secret" not in repr(exc.errors())
    assert {error["loc"] for error in exc.errors()} == locs
    if ("network", "proxy") in locs:
        assert "network.proxy" in str(exc)
        assert "ftp://u:***@h:1" in str(exc)


def test_network_proxies_from_file_reach_kwargs(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("network:\n  proxies:\n    - http://u:p@gw:1\n    - gw:2:u:p\n")
    config = load_config_from_file(path)
    assert config.to_kwargs()["proxies"] == ["http://u:p@gw:1", "gw:2:u:p"]
    assert config.network.proxy_lines() == (["http://u:p@gw:1", "gw:2:u:p"], "network.proxies")


def test_network_proxy_file_is_read_from_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows expanduser reads this
    (tmp_path / "proxies.txt").write_text("# list\ngw:1\n")
    path = tmp_path / "config.yaml"
    path.write_text("network:\n  proxy_file: ~/proxies.txt\n")
    config = load_config_from_file(path)
    assert config.to_kwargs()["proxies"] == ["# list", "gw:1"]
    label = f"proxy file {Path('~/proxies.txt')}"
    assert config.network.proxy_lines() == (["# list", "gw:1"], label)


def test_proxy_list_defaults_to_none():
    assert Config().to_kwargs()["proxies"] is None
    assert Config().network.proxy_lines() is None


@pytest.mark.parametrize(
    ("yaml_text", "locs"),
    [
        (
            "network:\n  proxies: [1, {gw: 'http://u1ser:s3cret@h:1'}]\n",  # kingfisher:ignore
            {("network", "proxies", 0), ("network", "proxies", 1)},
        ),
        (
            "network:\n  proxies: http://u1ser:s3cret@h:1\n",  # kingfisher:ignore
            {("network", "proxies")},
        ),
        ("network:\n  - proxies: [http://u1ser:s3cret@h:1]\n", {("network",)}),
        ("- network: {proxies: [http://u1ser:s3cret@h:1]}\n", {()}),  # kingfisher:ignore
    ],
)
def test_bad_network_proxies_error_hides_credentials(tmp_path, yaml_text, locs):
    path = tmp_path / "config.yaml"
    path.write_text(yaml_text)
    with pytest.raises(ValidationError) as info:
        load_config_from_file(path)
    exc = info.value
    for text in (str(exc), repr(exc.errors())):
        assert "s3cret" not in text
        assert "u1ser" not in text
    assert {error["loc"] for error in exc.errors()} == locs
    assert all(error["input"] == "<hidden>" for error in exc.errors())


def test_bad_non_proxy_value_keeps_its_input(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("network:\n  proxy: http://u:secret@h:1\n  timeout: abc\n")  # kingfisher:ignore
    with pytest.raises(ValidationError) as info:
        load_config_from_file(path)
    assert "input_value='abc'" in str(info.value)
    assert info.value.errors()[0]["input"] == "abc"


@pytest.mark.parametrize(
    ("yaml_text", "loc", "hint"),
    [
        ("scrape:\n  limt: 1\n", "scrape.limt", "did you mean 'limit'?"),
        ("scrap:\n  limit: 1\n", "scrap", "did you mean 'scrape'?"),
        ("output:\n  shema: unified\n", "output.shema", "did you mean 'schema'?"),
        ("network:\n  colour: red\n", "network.colour", None),
    ],
)
def test_unknown_config_key_is_rejected(tmp_path, yaml_text, loc, hint):
    path = tmp_path / "config.yaml"
    path.write_text(yaml_text)
    with pytest.raises(ValidationError) as info:
        load_config_from_file(path)
    message = str(info.value)
    assert loc in message
    assert "unknown key" in message
    if hint:
        assert hint in message
    else:
        assert "did you mean" not in message


def test_unknown_config_key_is_rejected_in_python():
    with pytest.raises(ValidationError):
        Config(scrape={"limt": 1})


def test_config_still_takes_output_schema_by_its_yaml_name():
    assert Config(output={"schema": "unified"}).output.schema_ == "unified"


def test_validate_config_attributes_errors_to_the_cli_by_location():
    data = {"scrape": {"limit": 0, "bail": -1}}
    with pytest.raises(ConfigError) as info:
        validate_config(data, {("scrape", "limit"): "--limit"})
    [line] = info.value.cli_errors
    assert line.startswith("Invalid value for --limit: Input should be greater than or equal to 1")
    assert info.value.file_error is not None
    assert [e["loc"] for e in info.value.file_error.errors()] == [("scrape", "bail")]


def test_validate_config_cli_errors_only_leave_no_file_error():
    with pytest.raises(ConfigError) as info:
        validate_config({"scrape": {"limit": 0}}, {("scrape", "limit"): "--limit"})
    assert info.value.file_error is None


@pytest.mark.parametrize("data", [["a"], "shop.com other.com"])
def test_validate_config_non_mapping_is_a_file_error(data):
    with pytest.raises(ConfigError) as info:
        validate_config(data, {("scrape", "limit"): "--limit"})
    assert info.value.cli_errors == []
    assert info.value.file_error is not None


def test_read_config_file_returns_empty_mapping_for_empty_file(tmp_path):
    path = tmp_path / "empty.yaml"
    path.write_text("")
    assert read_config_file(path) == {}


def test_find_config_file_prefers_the_explicit_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    explicit = tmp_path / "mine.yaml"
    explicit.write_text("")
    (tmp_path / "shopify-spy.yaml").write_text("")
    assert find_config_file(explicit) == explicit.resolve()
    assert find_config_file() == (tmp_path / "shopify-spy.yaml").resolve()


@pytest.mark.parametrize(
    "name", ["weekly", "weekly.v2", "nullable.x", "console", "com10", "A+b_c-1", "a" * 100]
)
def test_output_name_accepts_portable_names(name):
    assert OutputConfig(name=name).name == name


@pytest.mark.parametrize(
    "name",
    [
        "a/b",
        "a\\b",
        "a:b",
        "a b",
        "-x",
        ".hidden",
        "..",
        "weekly\n",
        "nul.x",
        "CON.weekly",
        "com1",
        "Lpt9",
        "aux",
        "a" * 101,
        "wöchentlich",
    ],
)
def test_output_name_rejects_unsafe_names(name):
    with pytest.raises(ValidationError):
        OutputConfig(name=name)


@pytest.mark.parametrize("name", ["", "  "])
def test_blank_output_name_is_unset(name):
    assert OutputConfig(name=name).name is None
