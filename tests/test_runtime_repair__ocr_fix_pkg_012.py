"""OCR fix pkg_012: runtime_repair ordering + shipped relative `home`."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "packaging"))

from app_main import runtime_repair  # noqa: E402

_POSTINSTALL_STUB = """
from pathlib import Path

def load_layer_config(layer_path):
    base = layer_path.parent / "cpython-3.12"
    return {
        "base_python_path": base / "bin" / "python",
        "py_version": "3.12.13",
        "pylib_paths": [base / "lib" / "python3.12" / "site-packages"],
        "dynlib_paths": [],
        "site_path": layer_path / "lib" / "python3.12" / "site-packages",
    }

def generate_pyvenv_cfg(base_python_path, py_version):
    home = base_python_path.parent
    return f"home = {home}\\nversion = {py_version}\\n"

def generate_sitecustomize(pylib_paths, dynlib_paths, *, include_missing_dynlib_paths=False):
    lines = ["from site import addsitedir"]
    lines += [f"addsitedir({str(p)!r})" for p in pylib_paths]
    return "\\n".join(lines) + "\\n"
"""


def _make_layer(runtimes: Path, name: str, home: str) -> Path:
    layer = runtimes / name
    (layer / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
    (layer / "postinstall.py").write_text(_POSTINSTALL_STUB, encoding="utf-8")
    (layer / "pyvenv.cfg").write_text(f"home = {home}\nversion = 3.12.13\n", encoding="utf-8")
    return layer


def test_shipped_relative_home_inside_runtimes_is_untouched(tmp_path, monkeypatch):
    """A relative home (what build.py writes) pointing inside runtimes is portable.

    Resolving it against the process CWD instead treated every packaged app as
    broken and rewrote files inside the signed bundle.
    """
    runtimes = tmp_path / "runtimes"
    (runtimes / "cpython-3.12" / "bin").mkdir(parents=True)
    layer = _make_layer(runtimes, "app-app-test", "../cpython-3.12/bin")
    before = (layer / "pyvenv.cfg").read_text(encoding="utf-8")
    # Launcher CWD is the bundle's Resources dir, not the layer directory.
    monkeypatch.chdir(tmp_path)

    runtime_repair.repair_layer_configs(runtimes)

    assert (layer / "pyvenv.cfg").read_text(encoding="utf-8") == before
    assert not (layer / "lib" / "python3.12" / "site-packages" / "sitecustomize.py").exists()


def test_relative_home_escaping_runtimes_is_repaired(tmp_path):
    runtimes = tmp_path / "runtimes"
    (runtimes / "cpython-3.12" / "bin").mkdir(parents=True)
    (tmp_path / "elsewhere" / "bin").mkdir(parents=True)
    layer = _make_layer(runtimes, "app-app-test", "../../elsewhere/bin")

    runtime_repair.repair_layer_configs(runtimes)

    cfg = (layer / "pyvenv.cfg").read_text(encoding="utf-8")
    assert str(runtimes / "cpython-3.12" / "bin") in cfg


def test_pyvenv_cfg_is_written_after_sitecustomize(tmp_path, monkeypatch):
    """pyvenv.cfg is the completion marker, so it must be written last."""
    runtimes = tmp_path / "runtimes"
    (runtimes / "cpython-3.12" / "bin").mkdir(parents=True)
    _make_layer(runtimes, "app-app-test", str(tmp_path / "stale"))

    calls: list[str] = []
    original = runtime_repair._write_atomic

    def tracking_write(path, content):
        calls.append(path.name)
        original(path, content)

    monkeypatch.setattr(runtime_repair, "_write_atomic", tracking_write)
    runtime_repair.repair_layer_configs(runtimes)

    assert calls == ["sitecustomize.py", "pyvenv.cfg"]
