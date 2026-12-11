"""Cliente HTTP resiliente com retry, pool thread-safe e rate limiting."""

import threading
import time
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DEFAULT_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}


def create_resilient_session(
    retries: int = 3,
    backoff_factor: float = 0.5,
    pool_maxsize: int = 20,
) -> requests.Session:
    """Cria uma sessão requests configurada para lidar com rate limits e falhas transitórias."""
    session = requests.Session()
    retry_strategy = Retry(
        total=retries,
        backoff_factor=backoff_factor,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(
        max_retries=retry_strategy,
        pool_connections=pool_maxsize,
        pool_maxsize=pool_maxsize,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(DEFAULT_BROWSER_HEADERS)
    return session


class ThreadLocalSessionFactory:
    """Fornece uma sessão requests isolada por thread para uso seguro em ThreadPoolExecutor."""

    def __init__(
        self,
        retries: int = 3,
        backoff_factor: float = 0.5,
        pool_maxsize: int = 10,
    ) -> None:
        self._retries = retries
        self._backoff_factor = backoff_factor
        self._pool_maxsize = pool_maxsize
        self._local = threading.local()
        self._lock = threading.Lock()
        self._sessions: list[requests.Session] = []

    def get_session(self) -> requests.Session:
        """Retorna a sessão vinculada à thread atual, criando-a se necessário."""
        session = getattr(self._local, "session", None)
        if session is None:
            session = create_resilient_session(
                retries=self._retries,
                backoff_factor=self._backoff_factor,
                pool_maxsize=self._pool_maxsize,
            )
            self._local.session = session
            with self._lock:
                self._sessions.append(session)
        return session

    def close_all(self) -> None:
        """Fecha todas as sessões abertas nas threads para evitar vazamento de sockets."""
        with self._lock:
            sessions = list(self._sessions)
            self._sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass
        self._local = threading.local()

    def __enter__(self) -> "ThreadLocalSessionFactory":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close_all()


class RateLimiter:
    """Limitador de taxa thread-safe baseado em intervalo mínimo entre chamadas."""

    def __init__(self, calls_per_second: float = 4.0) -> None:
        self._min_interval = 1.0 / calls_per_second if calls_per_second > 0 else 0.0
        self._lock = threading.Lock()
        self._last_call = 0.0

    def acquire(self) -> None:
        """Aguarda o intervalo necessário antes de liberar a próxima requisição."""
        if self._min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_call
            if elapsed < self._min_interval:
                time.sleep(self._min_interval - elapsed)
            self._last_call = time.monotonic()
