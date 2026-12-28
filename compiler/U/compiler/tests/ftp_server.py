from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import FTPHandler
from pyftpdlib.servers import FTPServer
import logging
logging.disable(logging.CRITICAL)
auth = DummyAuthorizer()
auth.add_user("utest", "upass", "/tmp/ftproot", perm="elradfmwMT")
h = FTPHandler; h.authorizer = auth
h.banner = "welcome to the U test server"
FTPServer(("127.0.0.1", 2121), h).serve_forever()
