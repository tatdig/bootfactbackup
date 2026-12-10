"""Bootfact Backup: the manager, and the modules its agents share.

The manager schedules, dispatches jobs to the agents and collects what they
report; the agents capture, check and restore. The main parts:

``config``     parses and validates the YAML configuration
``errors``     the exception hierarchy shared by every layer
``db``         SQLite persistence: jobs, schedules, the sites' reports
``scheduler``  when each machine's backups, checks and sweeps are due
``dispatch``   jobs out to an agent over SSH, results back
``api``        the FastAPI application that the PHP frontend talks to
``cli``        the ``vmbackup`` command line entry point
``vcenter``    the manager's own vCenter, where a build has it
"""

__version__ = "0.2.2"

__all__ = ["__version__"]
