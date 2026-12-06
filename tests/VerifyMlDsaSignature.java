import java.io.BufferedReader;
import java.io.ByteArrayInputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.security.Signature;
import java.security.cert.CertificateFactory;
import java.util.Base64;

/** Test-only, independent verifier. All inputs are read from a private stdin pipe. */
class VerifyMlDsaSignature {
    public static void main(String[] args) throws Exception {
        var input = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.US_ASCII));
        var cert = CertificateFactory.getInstance("X.509").generateCertificate(
            new ByteArrayInputStream(Base64.getDecoder().decode(input.readLine())));
        var signature = Signature.getInstance(args[0]);
        signature.initVerify(cert.getPublicKey());
        signature.update(input.readLine().getBytes(StandardCharsets.US_ASCII));
        if (!signature.verify(Base64.getUrlDecoder().decode(input.readLine()))) {
            throw new IllegalStateException("Invalid ML-DSA signature");
        }
    }
}
