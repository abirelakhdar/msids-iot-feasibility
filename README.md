# MSIDS-IoT: experimental proof of concept

This repository contains the code and the recorded results of the experimental
proof of concept reported in Section 4 of the paper *A Trace-Driven Dual-Layer
Intrusion Detection Architecture for Smart Homes Built on Microservices and
Machine Learning* (A. El Akhdar, C. Baidada, A. Kartit, M. Hanine).

It implements the request path of the MSIDS-IoT architecture and a minimal
Security Guard Microservice as five Python (FastAPI) services, each in its own
Docker container:

| Service | Folder | Role |
|---|---|---|
| MS Gateway | `gateway/` | Single entry point; checks the user's token, reads the device state, asks the UMMS, builds the execution trace, signs it, calls the IDMS, forwards allowed commands, appends every trace to a chained, signed log and sends it to the SGMS |
| UMMS | `umms/` | Users, roles (administrator, user, guest) and login with short-lived signed tokens |
| IDMS | `idms/` | Checks the gateway's signature, computes 49 features from the trace and the recent history of the home, applies a replaceable detector, answers ALLOW or REJECT |
| DCMS | `dcms/` | Simulated lamp, thermostat and door lock with their states |
| SGMS | `sgms/` | Follows the behavior of each account over time (one Isolation Forest per account, plus count limits) and raises alerts; can suspend an account |

The execution trace is defined in `shared/trace_schema.py`; the Ed25519
signatures of traces and tokens are in `shared/signing.py`. Every hop uses HTTPS
with a test certificate authority.

The home, its accounts and its misuse are small and synthetic. The results show
that the architecture can be built, that its services interact as designed, and
what this costs; they do not measure detection performance on real households.

## Experiments and results

Table 9 of the paper lists the experiments. Each one, with its code and results:

| Experiment (paper) | Code | Results |
|---|---|---|
| Six requests through the services (Table 6, Listing 1) | `experiments/mvp_demo.py` | `results/mvp_https/` |
| No detector, a rule and two trained models in the IDMS, 199 requests, four runs; SGMS; IDMS stopped; chained log checked (Table 7, Figure 7, Sections 4.4 and 4.6) | `experiments/feasibility/run.py` | `results/feasibility_d10/https_full/` |
| The same run on four versions of the prototype (Section 4.3) | `run.py` with `docker-compose.feasibility-variants.yml` | `results/feasibility_d10/` (`http_full`, `https_full`, `https_no_sgms`, `https_plain`) |
| Misuse made differently from training (Section 4.5) | `experiments/feasibility/variant_test.py` | `results/feasibility_variants/` |
| Load test, 30 homes, one to three IDMS copies, three runs (Table 8, Figure 8) | `experiments/feasibility/load_rounds.py` | `results/load_rounds/` |

Table 7 of the paper (`results/feasibility_d10/https_full/summary.json`; one row
per request in `requests.csv`), on a laptop with 8 logical processors, Windows 11
and Docker Desktop. Precision, recall, F1 and false positive rate are computed on
the 196 requests that reach the IDMS:

| Detector | Blocked: misuse (of 24) / legitimate (of 172) | Precision / recall / F1 / FPR | IDMS alone, median (p95), ms | Whole request, median (p95), ms |
|---|---|---|---|---|
| None | 0 / 0 | – / 0.00 / 0.00 / 0% | 2.9 (4.0) | 18.6 (23.5) |
| Rule (single-rule control baseline) | 3 / 0 | 1.00 / 0.13 / 0.22 / 0% | 3.1 (3.9) | 18.9 (23.6) |
| Decision tree | 21 / 9 | 0.70 / 0.88 / 0.78 / 5.2% | 3.6 (4.1) | 19.5 (24.9) |
| SVM | 21 / 0 | 1.00 / 0.88 / 0.93 / 0% | 5.9 (6.4) | 21.9 (35.4) |

With the SVM, the IDMS caught 9 of the 12 misuse episodes, the SGMS 6 and both
layers together all 12, with 3 SGMS false alarms in 18 days. With the IDMS
stopped, requests were refused after about one second (`IDMS_TIMEOUT`) and no
device changed state.

In the load test (Table 8, `results/load_rounds/medians.json`), one IDMS copy
with the SVM saturated near 100 requests per second; two copies served 100 per
second without error; beyond about 150 to 200 requests per second the laptop
itself was full.

Earlier runs, kept for the record: `results/mvp/` (the six requests over HTTP),
`results/feasibility/` (October 2026, HTTP) and `results/feasibility_tls/`
(12 November 2026, HTTP and HTTPS, before tokens, signatures and the SGMS were
added). Latencies differ from one session to the next, so versions are only
compared within the same session.

## Reproduce

Requirements: Docker with Docker Compose, Python 3.11 or later, and the `openssl`
command for the test certificates.

    pip install -r requirements.txt -r requirements-ml.txt
    python -m experiments.feasibility.make_certs    # test certificates and signing keys
    pytest                                          # the scenarios in one process, without Docker

The keys and certificates are generated locally and are not part of the
repository.

Six requests (Table 6):

    docker compose -f docker-compose.yml -f docker-compose.https.yml up -d --build
    FEASIBILITY_TLS=1 python -m experiments.mvp_demo
    docker compose -f docker-compose.yml -f docker-compose.https.yml down

Each request carries a set clock time (simulation mode), so the outcomes are the
same every time; the script stops with an error if one differs.

Detectors, SGMS and failure of the IDMS (Table 7, Figure 7). The trained models
are included (scikit-learn 1.9.1); the two training scripts rebuild them:

    python -m experiments.feasibility.train          # optional: decision tree and SVM
    python -m experiments.feasibility.train_sgms     # optional: SGMS
    docker compose -f docker-compose.feasibility.yml -f docker-compose.feasibility-https.yml up -d --build
    FEASIBILITY_TLS=1 FEASIBILITY_OUT=results/my_run python -m experiments.feasibility.run
    docker compose -f docker-compose.feasibility.yml -f docker-compose.feasibility-https.yml down
    pip install matplotlib                           # for the figures only
    FEASIBILITY_OUT=results/my_run python -m experiments.feasibility.plot

The versions without the SGMS, or without tokens, signatures, chained log and
SGMS, add `docker-compose.feasibility-variants.yml` and set
`FEASIBILITY_VARIANT=no_sgms` or `FEASIBILITY_VARIANT=plain` (see `run.py`).

The chained trace log of the paper's run can be checked with the public key of
that run, which is included:

    python -m experiments.feasibility.check_log results/feasibility_d10/https_full_log/traces.jsonl results/feasibility_d10/trace_signing.pub

Variant test (offline, no Docker):

    python -m experiments.feasibility.variant_test

Load test (starts and stops `docker-compose.load.yml` itself):

    python -m experiments.feasibility.load_rounds
    python -m experiments.feasibility.plot_load

Latency and CPU depend on the machine; the outcome of each request does not.

## Licence

MIT (see `LICENSE`).
