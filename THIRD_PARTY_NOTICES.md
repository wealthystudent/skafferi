# Third party notices

skafferi is licensed under Apache-2.0. Its runtime dependencies keep their own licenses. Most are MIT, BSD or Apache-2.0. The ones below use other licenses and are listed here so you can meet their terms when you redistribute skafferi, for example as a Docker image.

| Package | License | Source |
|---|---|---|
| recurring-ical-events | LGPL-3.0-or-later | https://github.com/PyCalendar/recurring-ical-events |
| x-wr-timezone | LGPL-3.0-or-later | https://github.com/PyCalendar/x-wr-timezone |
| certifi | MPL-2.0 | https://github.com/certifi/python-certifi |
| defusedxml | PSF-2.0 | https://github.com/tiran/defusedxml |
| typing-extensions | PSF-2.0 | https://github.com/python/typing_extensions |

The LGPL and MPL packages are used unmodified as separate Python packages. Their full license texts ship inside each installed package's `.dist-info` directory, and in the Docker image under `/opt/skafferi/lib/python3.12/site-packages/`. You may replace them with other compatible versions.

The Docker image is based on the official `python:3.12-slim-bookworm` image, which contains Debian packages under their own licenses (see `/usr/share/doc/*/copyright` in the image).

To list every runtime dependency and its license from a checkout:

```bash
uv export --no-dev --all-packages --no-hashes --no-emit-workspace --frozen
```
