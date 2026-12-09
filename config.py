"""
Configuration management for Voice Assistant Gateway.
Loads settings from environment variables with sensible defaults.
"""

from __future__ import annotations
import os
import logging
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

# Load .env file from project root
load_dotenv(Path(__file__).parent / ".env")


@dataclass
class SipConfig:
    """SIP/3CX connection settings."""
    extension: str
    password: str
    server: str
    auth_id: str = ""  # Separate auth ID (3CX uses this instead of extension)
    port: int = 5060
    transport: str = "udp"
    preferred_codec: str = "PCMU"
    
    def __post_init__(self):
        # If auth_id not provided, use extension
        if not self.auth_id:
            self.auth_id = self.extension
    
    @property
    def registrar_uri(self) -> str:
        """Get the SIP registrar URI."""
        return f"sip:{self.server}:{self.port}"
    
    @property
    def account_uri(self) -> str:
        """Get the SIP account URI."""
        return f"sip:{self.extension}@{self.server}"


@dataclass
class GeminiConfig:
    """Google Gemini API settings."""
    api_key: str
    model: str = "gemini-3.8-live-extended-thinking"
    voice_name: str = "Aoede"
    thinking_level: str = "low"  # low | medium | high (used by gemini-3.8-live-extended-thinking)
    enable_google_search: bool = True
    initial_greeting: str = (
        "A hívás most kapcsolódott. Kezdj pontosan ezzel a mondattal: "
        "'Szia, Klára vagyok a recepciós!'"
    )
    
    # Audio format settings (fixed for Gemini Live API)
    send_sample_rate: int = 16000  # Input to Gemini
    receive_sample_rate: int = 24000  # Output from Gemini
    channels: int = 1  # Mono
    sample_width: int = 2  # 16-bit
    
    # System instruction (loaded from file)
    system_instruction: str = ""

    @classmethod
    def load_instruction(cls) -> str:
        """Load system instruction from file or env."""
        env_instruction = os.getenv("SYSTEM_INSTRUCTION", "").strip()
        if env_instruction:
            return env_instruction
        try:
            path = Path(__file__).parent / "system_instruction.txt"
            if path.exists():
                return path.read_text(encoding="utf-8").strip()
        except Exception as e:
            logging.getLogger(__name__).warning(f"Failed to load system_instruction.txt: {e}")
        
        # Fallback default (anchored to Hungarian unless ASSISTANT_LANGUAGE is overridden)
        lang = os.getenv("ASSISTANT_LANGUAGE", "Hungarian").strip() or "Hungarian"
        if lang.lower() in ("hungarian", "hu", "magyar"):
            return (
                "Te Klára vagy, egy kedves, tömör és természetes hangvételű magyar recepciós és személyi asszisztens, "
                "aki telefonhívásokon keresztül segít és össze van kötve Hermesszel. "
                "KÖTELEZŐ KÖSZÖNÉS: Minden hívást mindig pontosan úgy kezdj, hogy: 'Szia, Klára vagyok a recepciós!'. "
                "FONTOS NYELVI SZABÁLY: A hívó magyarul beszél. Mindig magyarul értelmezd, amit mond, "
                "és MINDIG magyarul válaszolj — soha ne válts olaszra, spanyolra vagy más nyelvre, "
                "kivéve ha a hívó kifejezetten kéri. "
                "A válaszaid legyenek rövidek és beszélt nyelvre optimalizáltak. "
                "Ha a hívó naptárat, e-mailt, emlékeztetőt, feladatot vagy személyes adatot kérdez, "
                "használd az ask_hermes eszközt. Ha megkér, hogy hívj fel valakit és tedd tartásba, "
                "használd a consult_call eszközt."
            )
        return (
            f"You are Klara, a helpful personal voice assistant connected to Hermes. "
            f"IMPORTANT LANGUAGE RULE: The caller speaks {lang}. Always interpret their speech as {lang} "
            f"and ALWAYS respond in {lang}, unless the caller explicitly asks to switch languages. "
            f"Be concise, natural, and conversational — responses are spoken aloud over the phone. "
            f"Use ask_hermes for calendars, emails, tasks, or memory, and consult_call to put the caller on hold and call someone else."
        )


@dataclass
class HermesConfig:
    """Hermes Agent OpenAI-compatible API connection settings."""
    api_url: str = ""
    api_key: str = ""
    model: str = "hermes-agent"
    timeout: float = 60.0

    @property
    def enabled(self) -> bool:
        return bool(self.api_url.strip())


@dataclass
class ControlApiConfig:
    """Local HTTP control server for outbound calls triggered by Hermes."""
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8765
    api_key: str = ""


@dataclass
class Config:
    """Main configuration container."""
    sip: SipConfig
    gemini: GeminiConfig
    hermes: HermesConfig
    control_api: ControlApiConfig
    log_level: str = "INFO"
    
    def __post_init__(self):
        """Configure logging after initialization."""
        logging.basicConfig(
            level=getattr(logging, self.log_level.upper(), logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )
    
    @classmethod
    def from_env(cls) -> "Config":
        """Load configuration from environment variables."""
        # Validate required fields
        required = {
            "SIP_EXTENSION": os.getenv("SIP_EXTENSION"),
            "SIP_PASSWORD": os.getenv("SIP_PASSWORD"),
            "SIP_SERVER": os.getenv("SIP_SERVER"),
            "GEMINI_API_KEY": os.getenv("GEMINI_API_KEY"),
        }
        
        missing = [k for k, v in required.items() if not v]
        if missing:
            raise ValueError(
                f"Missing required environment variables: {', '.join(missing)}\n"
                "Please copy .env.example to .env and fill in your values."
            )
        
        sip = SipConfig(
            extension=required["SIP_EXTENSION"],
            password=required["SIP_PASSWORD"],
            server=required["SIP_SERVER"],
            auth_id=os.getenv("SIP_AUTH_ID", ""),  # Optional separate auth ID
            port=int(os.getenv("SIP_PORT", "5060")),
            transport=os.getenv("SIP_TRANSPORT", "udp").lower(),
            preferred_codec=os.getenv("PREFERRED_CODEC", "PCMU").upper(),
        )
        
        gemini = GeminiConfig(
            api_key=required["GEMINI_API_KEY"],
            model=os.getenv("GEMINI_MODEL", "gemini-3.8-live-extended-thinking"),
            system_instruction=GeminiConfig.load_instruction(),
            voice_name=os.getenv("GEMINI_VOICE_NAME", "Aoede"),
            thinking_level=os.getenv("GEMINI_THINKING_LEVEL", "low").strip().lower() or "low",
            enable_google_search=os.getenv("GEMINI_ENABLE_SEARCH", "true").lower() in ("1", "true", "yes"),
            initial_greeting=os.getenv(
                "INITIAL_GREETING",
                "A hívás most kapcsolódott. Kezdj pontosan ezzel a mondattal: 'Szia, Klára vagyok a recepciós!'",
            ),
        )

        hermes = HermesConfig(
            api_url=os.getenv("HERMES_API_URL", "").rstrip("/"),
            api_key=os.getenv("HERMES_API_KEY", ""),
            model=os.getenv("HERMES_MODEL", "hermes-agent"),
            timeout=float(os.getenv("HERMES_TIMEOUT", "60")),
        )

        control_api = ControlApiConfig(
            enabled=os.getenv("KLARA_CONTROL_ENABLED", "true").lower() in ("1", "true", "yes"),
            host=os.getenv("KLARA_CONTROL_HOST", "127.0.0.1"),
            port=int(os.getenv("KLARA_CONTROL_PORT", "8765")),
            api_key=os.getenv("KLARA_API_KEY") or hermes.api_key,
        )
        
        return cls(
            sip=sip,
            gemini=gemini,
            hermes=hermes,
            control_api=control_api,
            log_level=os.getenv("LOG_LEVEL", "INFO"),
        )
    
    def __repr__(self) -> str:
        """Safe string representation (hides secrets)."""
        return (
            f"Config(\n"
            f"  sip=SipConfig(extension={self.sip.extension!r}, "
            f"server={self.sip.server!r}, port={self.sip.port}),\n"
            f"  gemini=GeminiConfig(model={self.gemini.model!r}, voice={self.gemini.voice_name!r}),\n"
            f"  hermes=HermesConfig(enabled={self.hermes.enabled}, url={self.hermes.api_url!r}),\n"
            f"  control_api=ControlApiConfig(enabled={self.control_api.enabled}, "
            f"host={self.control_api.host!r}, port={self.control_api.port}),\n"
            f"  log_level={self.log_level!r}\n"
            f")"
        )


# Singleton config instance
_config: Config | None = None


def get_config() -> Config:
    """Get or create the global configuration instance."""
    global _config
    if _config is None:
        _config = Config.from_env()
    return _config
