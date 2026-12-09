"""Assemble a validation-only companion wheel from an already downloaded release."""
import argparse
import hashlib
import io
from pathlib import Path
import tarfile
import zipfile

from wheel.wheelfile import WheelFile


VERSION = "0.0.0+validation.103.13.0"
NAME = "msal_symcrypt_validation"
TARGETS = {
    "win_amd64": ("90ea7631331d23a43e0abc7f7af89b44bda67cfa183a70a8b76d988d9d3036b8",
                  "dll/symcrypt.dll"),
    "linux_x86_64": ("c3aa92e01a3c15e33b54ca3d5e49b62076a72d4e84b3b80e2f8f4d6877427269",
                     "./lib/libsymcrypt.so.103.13.0"),
}


def build(archive, output, target):
    digest, library = TARGETS[target]
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Upstream release archive digest mismatch")
    if target == "win_amd64":
        with zipfile.ZipFile(io.BytesIO(data)) as source:
            binary, license_, notice = map(source.read, (library, "LICENSE.txt", "NOTICE.txt"))
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as source:
            binary, license_, notice = (source.extractfile(name).read()
                                        for name in (library, "./LICENSE.txt", "./NOTICE.txt"))
    tag = "py3-none-" + target
    dist = f"{NAME}-{VERSION}.dist-info"
    output.mkdir(parents=True, exist_ok=True)
    with WheelFile(output / f"{NAME}-{VERSION}-{tag}.whl", "w") as wheel:
        wheel.writestr(f"{NAME}/__init__.py", Path(__file__).with_name(NAME).joinpath("__init__.py").read_bytes())
        wheel.writestr(f"{NAME}/{Path(library).name}", binary)
        wheel.writestr(f"{dist}/licenses/SymCrypt-LICENSE.txt", license_)
        wheel.writestr(f"{dist}/licenses/SymCrypt-NOTICE.txt", notice)
        wheel.writestr(f"{dist}/licenses/MSAL-LICENSE.txt", Path(__file__).resolve().parents[2].joinpath("LICENSE").read_bytes())
        wheel.writestr(f"{dist}/METADATA", f"""Metadata-Version: 2.4
Name: {NAME}
Version: {VERSION}
Summary: Private validation companion for MSAL ML-DSA assertions
Description-Content-Type: text/plain
Requires-Python: >=3.9
Classifier: Private :: Do Not Upload
License-File: SymCrypt-LICENSE.txt
License-File: SymCrypt-NOTICE.txt
License-File: MSAL-LICENSE.txt
Requires-Dist: cryptography>=45
Requires-Dist: cffi>=1.15,<3
Requires-Dist: pyasn1-modules>=0.4.2,<0.5

Validation only. Includes a private Microsoft SymCrypt v103.13.0 shared library.
Not approved for product redistribution or package-index publication.
""")
        wheel.writestr(f"{dist}/WHEEL", f"Wheel-Version: 1.0\nGenerator: msal-validation\nRoot-Is-Purelib: false\nTag: {tag}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("platform", choices=TARGETS)
    args = parser.parse_args()
    build(args.archive, args.output, args.platform)
