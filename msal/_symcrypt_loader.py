"""Discover the private companion only beside the installed MSAL wheel."""
import base64
import csv
from email.parser import BytesHeaderParser
from functools import lru_cache
import hashlib
from importlib import machinery, util
from pathlib import Path
import sys
import zipimport

from .sku import __version__


_NAME = "msal_symcrypt_validation"
_ERROR = ("ML-DSA key loading requires a capable cryptography/OpenSSL provider "
          "or the private SymCrypt validation wheel installed alongside MSAL")


def _recorded(root, name, versions, relative):
    # Read only sibling wheel files. Distribution.discover() can invoke arbitrary
    # sys.meta_path hooks; the existence of an importable package alone is not proof.
    matches = list(root.glob(name + "-*.dist-info"))
    if len(matches) != 1:
        raise ValueError(_ERROR)
    info, = matches
    path = root / relative
    for file in (path, info / "METADATA", info / "RECORD"):
        if file.resolve(strict=True) != file:
            raise ValueError(_ERROR)
    metadata = BytesHeaderParser().parsebytes((info / "METADATA").read_bytes())
    version = metadata["Version"]
    if (metadata.get_all("Version") != [version] or version not in versions
            or info.name != f"{name}-{version}.dist-info"
            or len(metadata.get_all("Name", [])) != 1
            or metadata["Name"].lower().replace("-", "_") != name):
        raise ValueError(_ERROR)
    data = path.read_bytes()
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    with (info / "RECORD").open(encoding="utf-8", newline="") as record:
        entries = [row for row in csv.reader(record) if row and row[0] == relative]
    if entries != [[relative, "sha256=" + digest, str(len(data))]]:
        raise ValueError(_ERROR)
    return data


def _check_origin(root, expected):
    # Use only standard filesystem/zip finders; do not invoke path hooks,
    # custom meta finders or attribute access on a preloaded module.
    if _NAME in sys.modules:
        raise ValueError(_ERROR)
    loaders = ((machinery.ExtensionFileLoader, machinery.EXTENSION_SUFFIXES),
               (machinery.SourceFileLoader, machinery.SOURCE_SUFFIXES),
               (machinery.SourcelessFileLoader, machinery.BYTECODE_SUFFIXES))
    for entry in sys.path:
        if not isinstance(entry, str):
            continue
        directory = Path(entry).resolve()
        if directory.is_dir():
            spec = machinery.FileFinder(str(directory), *loaders).find_spec(_NAME)
        else:
            try:
                finder = zipimport.zipimporter(str(directory))
            except zipimport.ZipImportError:
                continue
            if (finder.find_spec(_NAME) if hasattr(finder, "find_spec") else finder.find_module(_NAME)):
                break
            continue
        if spec is not None and spec.origin is not None:
            if directory == root and Path(spec.origin) == expected:
                return
            break
    raise ValueError(_ERROR)


@lru_cache(maxsize=1)
def _load_verified(path, source):
    spec = util.spec_from_file_location(_NAME, path, loader=machinery.SourceFileLoader(_NAME, str(path)))
    module = util.module_from_spec(spec)
    # Execute only the bytes checked against RECORD, not a second path lookup,
    # an ambient sys.modules entry, or a separately cached bytecode file.
    exec(compile(source, str(path), "exec", dont_inherit=True), module.__dict__)
    return module


def backend():
    from . import __file__ as msal_init
    root = Path(msal_init).resolve().parents[1]
    relative = _NAME + "/__init__.py"
    try:
        if (Path(msal_init).resolve() != root / "msal" / "__init__.py"
                or Path(__file__).resolve() != root / "msal" / "_symcrypt_loader.py"):
            raise ValueError(_ERROR)
        versions = (__version__, __version__ + "+symcrypt.validation")
        _recorded(root, "msal", versions, "msal/__init__.py")
        _recorded(root, "msal", versions, "msal/_symcrypt_loader.py")
        _check_origin(root, root / relative)
        source = _recorded(root, _NAME, ("0.0.0+validation.103.13.0",), relative)
    except (OSError, UnicodeError, csv.Error, RuntimeError) as exc:
        raise ValueError(_ERROR) from exc
    return _load_verified(root / relative, source)
