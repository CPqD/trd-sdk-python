import subprocess
import sys
from importlib.resources import files


def test_version():
    import cpqd.trd.sdk

    assert cpqd.trd.sdk.__version__ == "2.0.0a1"


def test_py_typed():
    assert files("cpqd.trd.sdk").joinpath("py.typed").is_file()


def test_core_without_heavy_dependencies():
    """The core only depends on httpx and pydantic: nothing from 1.x (Flask, gevent,
    cryptography) comes in with the import."""
    code = (
        "import sys, cpqd.trd.sdk; "
        "print(sorted({'cryptography', 'flask', 'gevent', 'requests'} & set(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_whoami_is_not_part_of_the_sdk():
    import cpqd.trd.sdk as sdk

    assert not hasattr(sdk.TranscriptionClient, "webhook_whoami")
    assert not hasattr(sdk.AsyncTranscriptionClient, "webhook_whoami")
    assert "WebhookWhoami" not in sdk.__all__
