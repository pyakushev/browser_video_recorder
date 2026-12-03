# Sample run

Produced with the unpacked QWFV 1.0.0 extension, the project PostgreSQL database and the local
web service, against a real Magento shop (`https://samenfest.de`).

- `address_results.sample.json` — per-company result: `status=recorded`, extension id, cart
  ground truth, `city_autofilled=true`, `street_suggested=true`, final address
  `79111 Freiburg, Erica-Sinauer-Straße 10`.
- `videos/01_Samenfest.webm` — 1280×720, cursor/click annotations, QWFV suggestion list for the
  street, no order submitted.

The video URL in the JSON points at the local service used for the run; the committed `.webm` is
the canonical sample. Manual runs used for validation are kept outside this folder (and are
git-ignored), so `samples/` contains only the curated sample.
