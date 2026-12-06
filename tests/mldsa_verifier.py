import base64
from pathlib import Path
import subprocess

from cryptography.hazmat.primitives.serialization import Encoding


def verify_with_jdk(java_home, algorithm, cert, assertion):
    protected_payload, signature = assertion.rsplit(b".", 1)
    lines = (base64.b64encode(cert.public_bytes(Encoding.DER)), protected_payload, signature)
    args = [str(Path(java_home, "bin", "java")),
            str(Path(__file__).with_name("VerifyMlDsaSignature.java")), algorithm]
    # Never echo the command's stdin into CI diagnostics.
    result = subprocess.run(args, input=b"\n".join(lines) + b"\n",
                            capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError("Independent JDK signature verification failed")
