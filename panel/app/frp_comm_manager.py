"""FRP communication manager for panel-node communication"""
import hashlib
import os
import secrets
import socket
import subprocess
import time
import logging
from pathlib import Path
from typing import Dict, Optional
import asyncio

import httpx

logger = logging.getLogger(__name__)


def node_proxy_name(node_id: str) -> str:
    """Name a node agent gives its FRP proxy (node/app/frp_comm_client.py)."""
    return "node_" + node_id.replace("-", "")[:12]


def node_frp_port(node_id: str) -> int:
    """Remote port a node agent asks frps for (node/app/frp_comm_client.py): a hash, so
    two nodes can collide; frps then refuses the second one."""
    return 10000 + int(hashlib.md5(node_id.encode()).hexdigest()[:8], 16) % 10000


def _free_local_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


class FrpCommManager:
    """Manages FRP server for panel-node communication"""
    
    @staticmethod
    def _resolve_config_dir() -> Path:
        """Resolve a writable config dir that works on both Docker and native installs.

        Order: FRP_COMM_DIR env -> directory next to the SQLite DB (DB_PATH) ->
        a 'data/frp_comm' folder under the current working directory.
        """
        env_dir = os.environ.get("FRP_COMM_DIR")
        if env_dir:
            return Path(env_dir)
        db_path = os.environ.get("DB_PATH")
        if db_path:
            try:
                return Path(db_path).expanduser().resolve().parent / "frp_comm"
            except Exception:
                pass
        return Path.cwd() / "data" / "frp_comm"

    def __init__(self):
        self.config_dir = self._resolve_config_dir()
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"Could not create FRP comm dir {self.config_dir}: {e}")
        self.process: Optional[subprocess.Popen] = None
        self.config_file = self.config_dir / "frps_comm.yaml"
        self.log_file = self.config_dir / "frps_comm.log"
        self.enabled = False
        self.port = 7000
        self.token: Optional[str] = None
        # Local-only frps admin API: the authoritative list of which proxy holds which port.
        self.admin_port: Optional[int] = None
        self._admin_user = "smite"
        self._admin_pass: Optional[str] = None
        self._proxy_cache = (0.0, None)
        self._proxy_lock: Optional[asyncio.Lock] = None
    
    def _resolve_binary_path(self) -> Path:
        """Resolve frps binary path"""
        env_path = os.environ.get("FRPS_BINARY")
        if env_path:
            resolved = Path(env_path)
            if resolved.exists() and resolved.is_file():
                return resolved
        
        common_paths = [
            Path("/usr/local/bin/frps"),
            Path("/usr/bin/frps"),
        ]
        
        for path in common_paths:
            if path.exists() and path.is_file():
                return path
        
        resolved = subprocess.run(["which", "frps"], capture_output=True, text=True)
        if resolved.returncode == 0 and resolved.stdout.strip():
            return Path(resolved.stdout.strip())
        
        raise FileNotFoundError(
            "frps binary not found. Expected at FRPS_BINARY, '/usr/local/bin/frps', or in PATH."
        )
    
    def start(self, port: int, token: Optional[str] = None) -> bool:
        """Start FRP server for panel-node communication"""
        if self.process and self.process.poll() is None:
            logger.warning("FRP communication server already running")
            return True
        
        try:
            self.port = port
            self.token = token
            
            # Node-API proxies are only used by the panel itself via 127.0.0.1; never
            # expose them on the public interface (that let anyone reach every node agent).
            config_content = f"""bindPort: {port}
proxyBindAddr: "127.0.0.1"
"""
            if token:
                config_content += f"""auth:
  method: token
  token: "{token}"
"""
            self.admin_port = int(os.environ.get("FRP_COMM_ADMIN_PORT") or _free_local_port())
            self._admin_pass = secrets.token_urlsafe(24)
            self._proxy_cache = (0.0, None)
            config_content += f"""webServer:
  addr: "127.0.0.1"
  port: {self.admin_port}
  user: "{self._admin_user}"
  password: "{self._admin_pass}"
"""
            
            with open(self.config_file, 'w') as f:
                f.write(config_content)
            
            try:
                binary_path = self._resolve_binary_path()
            except FileNotFoundError as e:
                logger.warning(f"FRP binary not found: {e}. FRP communication will not be available.")
                self.enabled = False
                return False
            
            cmd = [str(binary_path), "-c", str(self.config_file)]
            
            log_f = open(self.log_file, 'w', buffering=1)
            log_f.write(f"Starting FRP communication server on port {port}\n")
            log_f.write(f"Config: bind_port={port}, token={'set' if token else 'none'}\n")
            log_f.write(f"Command: {' '.join(cmd)}\n")
            log_f.flush()
            
            self.process = subprocess.Popen(
                cmd,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                cwd=str(self.config_dir),
                start_new_session=True
            )
            
            time.sleep(1.0)
            if self.process.poll() is not None:
                if self.log_file.exists():
                    with open(self.log_file, 'r') as f:
                        error_output = f.read()
                else:
                    error_output = "Log file not found"
                error_msg = f"FRP communication server failed to start: {error_output[-500:] if len(error_output) > 500 else error_output}"
                logger.error(error_msg)
                self.enabled = False
                return False
            
            self.enabled = True
            logger.info(f"[FRP] FRP communication server started on port {port} (PID: {self.process.pid})")
            logger.info(f"[FRP] Panel is now ready to accept FRP connections from nodes")
            return True
            
        except Exception as e:
            logger.error(f"Failed to start FRP communication server: {e}")
            self.enabled = False
            return False
    
    def stop(self):
        """Stop FRP communication server"""
        if self.process:
            try:
                self.process.terminate()
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            except Exception as e:
                logger.warning(f"Error stopping FRP communication server: {e}")
            finally:
                self.process = None
                self.enabled = False
                logger.info("[FRP] FRP communication server stopped")
    
    def is_running(self) -> bool:
        """Check if server is running"""
        if not self.process:
            return False
        return self.process.poll() is None
    
    async def online_proxies(self, max_age: float = 5.0) -> Optional[Dict[str, int]]:
        """{proxy name: remote port} for every tcp proxy frps reports online.

        None when frps (or its admin API) cannot be asked: callers must then not use FRP."""
        if not self.is_running() or not self._admin_pass or not self.admin_port:
            return None
        if self._proxy_lock is None:
            self._proxy_lock = asyncio.Lock()
        async with self._proxy_lock:
            ts, cached = self._proxy_cache
            if cached is not None and time.monotonic() - ts < max_age:
                return cached
            try:
                async with httpx.AsyncClient(timeout=3.0) as cl:
                    r = await cl.get(f"http://127.0.0.1:{self.admin_port}/api/proxy/tcp",
                                     auth=(self._admin_user, self._admin_pass))
                    r.raise_for_status()
                    data = r.json()
            except Exception as e:
                logger.warning(f"[FRP] cannot read the proxy list from frps: {e}")
                # Remember the failure briefly (empty = nobody confirmed -> direct HTTP)
                # so a stuck admin API is not retried by every concurrent caller.
                self._proxy_cache = (time.monotonic(), {})
                return None
            online: Dict[str, int] = {}
            for p in data.get("proxies") or []:
                if str(p.get("status", "")).lower() != "online":
                    continue
                conf = p.get("conf") or {}
                port = conf.get("remotePort") or conf.get("remote_port")
                if p.get("name") and port:
                    online[str(p["name"])] = int(port)
            self._proxy_cache = (time.monotonic(), online)
            return online

    def get_config(self) -> Dict[str, any]:
        """Get current configuration"""
        return {
            "enabled": self.enabled,
            "port": self.port,
            "token": self.token,
            "running": self.is_running()
        }


frp_comm_manager = FrpCommManager()


