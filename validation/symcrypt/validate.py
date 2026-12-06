"""Secret-free branch CI; binary wheels and generated credentials never leave the job."""
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlretrieve
import xml.etree.ElementTree as ET

from build_wheel import build


ROOT = Path(__file__).resolve().parents[2]
TARGET = ("win_amd64", "windows-amd64-release-103.13.0-286762b7.zip") if os.name == "nt" else (
    "linux_x86_64", "linux-generic-amd64-release-103.13.0-286762b.tar.gz")


def run(*args, cwd=ROOT, env=None):
    subprocess.run(args, cwd=cwd, env=env, check=True)


def validate(work):
    assert platform.machine().lower() in ("amd64", "x86_64") and sys.maxsize > 2**32
    print("Runner:", os.environ["VALIDATION_RUNNER"], platform.platform(), platform.machine(),
          "image", os.environ.get("ImageVersion", "unknown"), flush=True)
    tag, asset = TARGET
    dist = work / "dist"
    archive = work / asset
    urlretrieve("https://github.com/microsoft/SymCrypt/releases/download/v103.13.0/symcrypt-" + asset, archive)
    build(archive, dist, tag)
    run(sys.executable, "-m", "build", "--wheel", "--outdir", dist,
        env=dict(os.environ, MSAL_BUILD_SYMCRYPT_VALIDATION="1"))
    consumer = work / "consumer"
    tests = consumer / "tests"
    tests.mkdir(parents=True)
    for name in ("__init__.py", "http_client.py", "test_ec_certificate.py", "test_mldsa_certificate.py",
                 "mldsa_wheel_consumer.py", "mldsa_verifier.py", "VerifyMlDsaSignature.java",
                 "symcrypt_fixtures.py", "symcrypt_consumer.py", "symcrypt_provider_boundary.py", "test_assertion.py",
                 "test_optional_thumbprint.py", "ec-explicit-parameters.pem",
                 "ecdsa-p256-rsa-issued.cer", "rsa-3072-rsa-issued.cer"):
        shutil.copy(ROOT / "tests" / name, tests)
    wheels = sorted(dist.glob("*.whl"))
    assert len(wheels) == 2
    sdk, = dist.glob("msal-*.whl")
    requirement = "msal[symcrypt]==" + sdk.name.split("-")[1]
    fixtures = work / "fixtures"
    for mode, python, crypto, jwt in (("native", sys.executable, "50.0.2", "2.15.1"),
                                      ("fallback", os.environ["OLD_PYTHON"], "45.0.7", "1.7.1")):
        venv = work / mode
        run(python, "-m", "venv", venv)
        py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        # Index resolution is ONLY for established third-party tools. Never
        # look up the proposed companion distribution on a public index.
        third_party = work / (mode + "-wheels")
        deps = ["cryptography==" + crypto, "PyJWT==" + jwt, "requests<3", "cffi<3",
                "pyasn1-modules==0.4.2", "pytest"]
        run(py, "-m", "pip", "download", "--dest", third_party, "--only-binary=:all:", *deps)
        # Test --target first: no MSAL, companion or test dependencies have
        # been installed into this interpreter's site-packages.
        for layout in ("target", "venv"):
            target = work / (mode + "-app")
            options = ["--target", str(target)] if layout == "target" else []
            run(py, "-m", "pip", "install", *options, "--no-index", "--only-binary=:all:",
                "--find-links", dist, "--find-links", third_party, requirement, *deps)
            env = dict(os.environ, MSAL_SOURCE_ROOT=str(ROOT), MSAL_MLDSA_TEST_JDK=os.environ["JAVA_HOME"],
                       MSAL_SYMCRYPT_FIXTURES=str(fixtures), MSAL_SYMCRYPT_MODE=mode, PYTHONNOUSERSITE="1")
            if layout == "target":
                env.update(PYTHONPATH=str(target), MSAL_TEST_TARGET=str(target))
            if mode == "native" and layout == "target":
                run(py, "-m", "tests.symcrypt_fixtures", fixtures, cwd=consumer, env=env)
            report = work / f"{mode}-{layout}.xml"
            boundary_tests = ["tests/symcrypt_provider_boundary.py"] if mode == "native" else []
            run(py, "-m", "pytest", "-q", "--tb=no", "tests/symcrypt_consumer.py",
                "tests/test_ec_certificate.py", "tests/test_assertion.py", "tests/test_optional_thumbprint.py",
                *boundary_tests, "--junitxml", report, cwd=consumer, env=env)
            cases = ET.parse(report).findall(".//testcase")
            failed = sum(c.find("failure") is not None or c.find("error") is not None for c in cases)
            skipped = sum(c.find("skipped") is not None for c in cases)
            assert len(cases) >= 105 and not failed and not skipped
            if boundary_tests:
                assert sum(c.get("name", "").startswith("test_certificate_provider_boundary[") for c in cases) == 6
            result = f"{tag} {mode} {layout}: passed={len(cases)}, failed={failed}, skipped={skipped}"
            print(result, flush=True)
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                print(result, file=summary)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        for wheel in wheels:
            print(f"`{wheel.name}` SHA-256 `{hashlib.sha256(wheel.read_bytes()).hexdigest()}`", file=summary)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as folder:
        validate(Path(folder))
