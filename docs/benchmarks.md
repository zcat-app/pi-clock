# Speech on Raspberry Pi 3

The kiosk generates whole announcements in the background and caches WAV files by voice, language and text. A cached repeat avoids loading a model. The experiments directory contains optional research prototypes.

These historical measurements used a Raspberry Pi 3 Model B running 32-bit Raspberry Pi OS, Kasandra and Amy, two trips per announcement, and synthetic inputs. They predate the current Czech pronunciation changes. Values are seconds to complete audio, excluding audible playback. The resident model was preloaded. A changed time means one of the two trips changed.

| Case | Whole file | Resident Piper | Small fragments | Complete trips with warm Piper |
| --- | ---: | ---: | ---: | ---: |
| Czech, new | 20.56 | 15.05 | 45.93 | 21.91 |
| English, new | 16.09 | 13.63 | 32.12 | 16.56 |
| Czech, changed time | 20.85 | 15.30 | 9.33 | 8.53 |
| English, changed time | 15.59 | 12.83 | 6.23 | 7.93 |

Cold complete-trip generation took 24.38 s in Czech and 20.80 s in English. Cached whole-file repeats took about 0.6 ms. Small fragments introduced audible pauses. Reusing an entire trip helped on partial updates but required more storage and a resident worker. The shipping app retains the whole-file approach.

Treat these as illustrative. The whole-file and resident new cases used medians of three trials. Some changed cases and hybrid runs used single clean trials. Fragment cold timings summed individual active intervals. Validation overhead and device load differed. No guaranteed speedup or speaker latency is implied.
