"""Russian pharmaceutical demand and net revenue model."""

from .model import InputError, calculate
from .research import research as research_candidate

__all__ = ["InputError", "calculate", "research_candidate"]
