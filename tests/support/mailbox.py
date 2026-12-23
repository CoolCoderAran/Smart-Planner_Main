"""A small mail server on this computer, so that the tests use the real ``smtplib`` and never the network."""
import base64
import email
import email.policy
import socketserver
import ssl
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace


def certificate(folder):
    """A key and a self-signed certificate for ``localhost`` in one file; returns its path."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key, name = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    path = folder / "localhost.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
                     + cert.public_bytes(serialization.Encoding.PEM))
    return str(path)


class _Session(socketserver.StreamRequestHandler):
    def say(self, *lines):
        self.wfile.write("".join(line + "\r\n" for line in lines).encode())

    def handle(self):
        encrypted = signed_in = False
        self.say("220 ready")
        for line in iter(lambda: self.rfile.readline(), b""):                   # rfile is another one after STARTTLS
            words = line.decode().split()
            verb = words[0].upper()
            self.server.commands.append(verb)
            if verb == "EHLO":
                self.say(*["250-localhost"] + ["250-STARTTLS"] * (bool(self.server.cert) and not encrypted) + ["250 AUTH PLAIN"])
            elif verb == "STARTTLS":
                self.say("220 go ahead")
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(self.server.cert)
                self.request, encrypted = context.wrap_socket(self.request, server_side=True), True
                self.setup()                                                    # reads and writes through TLS from now on
            elif verb == "AUTH":
                user, password = base64.b64decode(words[2]).decode().split("\0")[1:]
                signed_in = (user, password) == self.server.login
                self.say("235 welcome" if signed_in else f"535 5.7.8 {user} with {password} is wrong")
            elif verb == "DATA":
                self.say("354 go on")
                raw = b"".join(iter(self.rfile.readline, b".\r\n"))
                self.server.mails.append(SimpleNamespace(message=email.message_from_bytes(raw, policy=email.policy.default), raw=raw,
                                                         encrypted=encrypted, signed_in=signed_in))
                self.say("250 accepted")
            else:
                self.say("221 bye" if verb == "QUIT" else "250 ok")


class MailServer(socketserver.ThreadingTCPServer):
    """``mails``: what arrived; ``commands``: what the client said. Without ``cert`` it offers no encryption."""
    daemon_threads = True

    def __init__(self, cert=None, login=("mailer", "smtp-s3cret")):
        super().__init__(("127.0.0.1", 0), _Session)
        self.cert, self.login, self.mails, self.commands = cert, login, [], []
        self.port = self.server_address[1]

    def __enter__(self):
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def __exit__(self, *_):
        self.shutdown()
        self.server_close()

    def handle_error(self, request, client_address):
        """A client that hangs up in the middle is part of the tests."""
