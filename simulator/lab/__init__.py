"""Modular, deterministic SolarGuard AI simulation laboratory (SYNTHETIC only)."""
from simulator.lab.clock import VirtualClock
from simulator.lab.scenarios import SCENARIO_MANIFESTS, list_scenarios, get_scenario
from simulator.lab.runner import SimulationRunner

__all__ = ['VirtualClock', 'SCENARIO_MANIFESTS', 'list_scenarios', 'get_scenario', 'SimulationRunner']
