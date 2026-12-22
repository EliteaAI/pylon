""" Plugin requirements: pip must resolve packages in the order they are imported (#8063) """

import json
import subprocess
import sys
import types
import zipfile

import pytest

from pylon.core.providers.requirements.folder import Provider
from pylon.core.tools.module import manager as manager_module
from pylon.core.tools.module.manager import ModuleManager


def _make_wheel(folder, version):
    info = f"demo_pkg-{version}.dist-info"
    files = {
        "demo_pkg/__init__.py": f"VERSION = {version!r}\n",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: demo-pkg\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = "".join(f"{name},,\n" for name in [*files, f"{info}/RECORD"])
    with zipfile.ZipFile(folder / f"demo_pkg-{version}-py3-none-any.whl", "w") as wheel:
        for name, data in {**files, f"{info}/RECORD": record}.items():
            wheel.writestr(name, data)


@pytest.fixture(name="boot", params=[False, True], ids=["user", "prefix"])
def _boot(request, tmp_path):
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    for version in ("1.0", "2.0"):
        _make_wheel(wheels, version)

    def boot(*pins, mode="relaxed"):
        """ Prepare plugins in load order, return the version imported at runtime """
        provider = Provider(None, {"path": str(tmp_path / "requirements")})
        provider.init()
        manager = ModuleManager.__new__(ModuleManager)
        manager.settings = {"requirements": {
            "cache": str(tmp_path / "cache"), "mode": mode,
            "no_index": True, "find_links": str(wheels),
            "install_via_prefix": request.param,
        }}
        manager.setting_overrides = {}
        manager.temporary_objects = []
        manager.descriptors = {}
        manager.providers = {"requirements": provider}
        manager.pylon_requirements_hash = "same"
        manager.pylon_requirements_changed = False
        descriptors = [
            types.SimpleNamespace(name=name, requirements=requirements, prepared=False)
            for name, requirements in pins
        ]
        _, _, constraints = manager._prepare_modules(descriptors)
        assert all(item.prepared for item in descriptors)
        # activate_path() inserts at 0, so the last plugin comes first
        paths = [item.requirements_path for item in reversed(descriptors)]
        version = subprocess.check_output([
            sys.executable, "-c",
            f"import sys; sys.path[:0] = {paths!r}; import demo_pkg; print(demo_pkg.VERSION)",
        ], text=True, cwd=tmp_path).strip()
        return types.SimpleNamespace(version=version, constraints=constraints)

    boot.root = tmp_path / "requirements"
    return boot


def test_pin_changed_to_version_of_earlier_plugin(boot):
    assert boot(("first", "demo-pkg==2.0"), ("second", "demo-pkg==1.0")).version == "1.0"
    assert boot(("first", "demo-pkg==2.0"), ("second", "demo-pkg==2.0")).version == "2.0"
    assert not list((boot.root / "second").rglob("demo_pkg-1.0.dist-info"))


def test_fresh_install_when_earlier_plugins_disagree(boot):
    result = boot(
        ("first", "demo-pkg==1.0"), ("second", "demo-pkg==2.0"), ("third", "demo-pkg==1.0"),
    )
    assert result.version == "1.0"


def test_same_pin_is_not_installed_twice(boot):
    assert boot(("first", "demo-pkg==2.0"), ("second", "demo-pkg==2.0")).version == "2.0"
    assert not list((boot.root / "second").rglob("demo_pkg*"))


def test_folder_left_stale_by_old_pylon_is_repaired_once(boot, monkeypatch):
    pins = (("first", "demo-pkg==2.0"), ("second", "demo-pkg==2.0"))
    boot(("first", "demo-pkg==2.0"), ("second", "demo-pkg==1.0"))
    # Old pylon: nothing was installed, but the new hash was saved as good
    with monkeypatch.context() as patch:
        patch.setattr(manager_module, "REQUIREMENTS_CACHE_VERSION", "1")
        patch.setattr(ModuleManager, "install_requirements", lambda *_, **__: None)
        assert boot(*pins).version == "1.0"
    assert boot(*pins).version == "2.0"
    saved = json.loads((boot.root / "second.json").read_text())
    # Next start must not run pip again
    monkeypatch.setattr(ModuleManager, "install_requirements", None)
    assert boot(*pins).version == "2.0"
    assert json.loads((boot.root / "second.json").read_text()) == saved


def test_strict_mode_freezes_own_version(boot):
    # "second" already owns 2.0 when "first" moves to 2.0 as well
    boot(("first", "demo-pkg==1.0"), ("second", "demo-pkg==2.0"))
    result = boot(("first", "demo-pkg==2.0"), ("second", "demo-pkg==2.0"), mode="strict")
    with open(result.constraints[-1], encoding="utf-8") as file:
        assert "demo-pkg==2.0" in file.read()
