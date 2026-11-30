#!/usr/bin/env python3
"""Run the original PayPal recovery scenario on a private local database."""

from run_provider_recovery import main, run as run_scenario


def run():
    return run_scenario("paypal")


if __name__ == "__main__":
    main("paypal")
