# Tank 3 readings

Taken by hand at the inspection hatch, every second day at 07:00.
Day 0 is the morning the night shift found the bloom.

| Day | pH | Cloudiness (NTU) | Chlorophyll (µg/L) | Iron (mg/L) | Note |
|---:|---:|---:|---:|---:|---|
| 0 | 7.9 | 38 | 96 | 0.3 | Very green |
| 2 | 7.9 | 41 | 104 | 0.3 | Hatch closed and taped |
| 4 | 7.8 | 36 | 91 | 0.4 | Return line isolated |
| 6 | 7.6 | 29 | 70 | 0.5 | |
| 8 | 7.1 | 14 | 33 | 1.1 | After the first flush |
| 10 | 7.0 | 12 | 27 | 1.2 | |
| 12 | 6.9 | 11 | 24 | 1.3 | |
| 14 | 6.8 | 9 | 21 | 1.4 | Hopeful green |

## How fast does it grow?

With light and nutrients, the algae grow exponentially:

$$N(t) = N_0 \, e^{(\mu - d)\,t}$$

Here $N_0$ is the amount we start with, $\mu$ the growth rate and $d$ the loss
from flushing and UV. In the dark $\mu$ is close to zero, so the bloom shrinks
even before the lamp goes in. That is why the tape on the hatch matters.

## When are we done?

- pH between 6.0 and 6.4, three days in a row
- Cloudiness below 2 NTU
- Chlorophyll below 5 µg/L

Until then the return line stays closed and the greenhouse uses fresh water.
