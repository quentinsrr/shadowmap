from shadowmap.errors import ConfigError, describe


def test_describe_says_os_errors_in_plain_words(tmp_path):
    for path, reason in ((tmp_path / "nope.csv", "no such file"), (tmp_path, "is a folder, not a file")):
        try:
            path.read_text()
        except OSError as e:
            assert describe(e) == f"{path}: {reason}"
    assert describe(ConfigError("bad mapping")) == "bad mapping"
