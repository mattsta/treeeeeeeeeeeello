"""Biscuit, front left wheel: does the new bearing fit, and how long will it last?"""

from math import pi

# Sizes in millimetres. Tolerances are (lowest, highest) distance from nominal.
BORE = 40.0
SHAFT_TOLERANCE = (0.002, 0.018)
BORE_TOLERANCE = (-0.012, 0.0)

# Loads in newtons. A loaded rover is 1,900 kg on four wheels in lunar gravity.
WHEEL_LOAD = 1900 / 4 * 1.62
SHOCK_FACTOR = 2.5  # rocks, ramps, Kofi
DYNAMIC_RATING = 29_000  # load the bearing survives for a million turns
DUST_FACTOR = 0.01  # dust past the seal costs 99% of the textbook life

WHEEL_DIAMETER = 0.8  # metres
KM_PER_WEEK = 120


def interference() -> tuple[float, float]:
    """Return the loosest and tightest grip of the ring on the shaft, in mm."""
    loosest = SHAFT_TOLERANCE[0] - BORE_TOLERANCE[1]
    tightest = SHAFT_TOLERANCE[1] - BORE_TOLERANCE[0]
    return loosest, tightest


def life_km(load: float) -> float:
    """Return the distance that nine out of ten such bearings would reach."""
    million_turns = (DYNAMIC_RATING / load) ** 3  # exponent 3 is for ball bearings
    return million_turns * 1_000_000 * pi * WHEEL_DIAMETER / 1000


if __name__ == "__main__":
    loosest, tightest = interference()
    verdict = "press fit, good" if loosest > 0 else "may slip on the shaft"
    print(f"Fit on {BORE:.0f} mm shaft: {loosest:.3f} to {tightest:.3f} mm ({verdict})")

    clean = life_km(WHEEL_LOAD * SHOCK_FACTOR)
    dusty = clean * DUST_FACTOR
    print(f"Life when clean: {clean:,.0f} km")
    print(f"Life with dust:  {dusty:,.0f} km, {dusty / KM_PER_WEEK / 52:.0f} years")
