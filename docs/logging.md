# Logging description: vety-guardian-portal-back

This description covers which logs the preschool enrolment backend (vety-guardian-portal-back) writes to, what
they contain, and which of that data is personal data.


## Summary

| Log | Where it goes | Retention | Personal data |
|---|---|---|---|
| 1. Audit log | First the service's database (`ResilientLogEntry`), then Platta's audit Elastic | 5 years in Elastic; 30 days in the database after sending | User's identifier (uuid), Helsinki-profiili id, IP address, identifiers of the records accessed |
| 2. Application log | Container stderr → Platta's log collection (OpenShift Loki / Azure Log Analytics) | Platta's log collection retention (**fill in**) | Helsinki-profiili id (VTJ queries); in error cases possibly more (see section 2.2) |
| 3. uWSGI request log | Container stdout → same as the application log | Same as the application log | Client IP address, browser User-Agent, record identifiers in URL paths |
| 4. Sentry (error monitoring) | Sentry, if `SENTRY_DSN` is set | Sentry project retention (**fill in**) | Same as the application log's errors; URL path |

The logs **don't** contain SSNs, names, addresses, email addresses, phone
numbers or the contents of applications. The exceptions, where some of these can reach a log when something fails,
are listed in section 2.2.

Lines in all logs can be linked with the `request_id` (the `X-Request-ID` header, which Platta sets from the
Application Gateway trace id, or which the service generates).

## Identifiers in the logs

The logs contain no direct identifiers of people. They do contain pseudonymous identifiers that can be linked to a
person through the service's database or Helsinki-profiili, so they are personal data under the GDPR (Recital 26).

| Identifier | What it is | What it can be linked to |
|---|---|---|
| User uuid (`actor.uuid`) | The `sub` of the Helsinki-tunnistus token | The logged-in guardian (`authentication_customuser`) |
| Helsinki-profiili id (`helsinki_profile_id`) | The user's profile id in Helsinki-profiili | The guardian (database and Helsinki-profiili) |
| Application id | `PreschoolApplication.id` (UUID) | The application, and through it the child and the guardian |
| Guardian or child id | `PersonRecord.id` (UUID), a person fetched from VTJ | The guardian or child (name, henkilötunnus, address) |
| IP address | The client's IP address (first address in the `X-Forwarded-For` header) | The user's device and network connection |

## 1. Audit log

Implementation: `core/audit.py` (`audit()`), django-resilient-logger. Settings: `LOGGING["loggers"]["audit"]` and
`RESILIENT_LOGGER` in `core/settings.py`.

Every successful read, creation, change, deletion and disclosure of personal data is written to the audit log.
For changes, the entry is written to the database in the same transaction as the change. For reads, it is written
before the data is returned. If writing the entry fails, the request fails too. Platta's CronJobs
(`submit_unsent_entries`) send the entries to Platta's audit Elastic, where they are kept for 5 years. Sent rows
are deleted from the database after 30 days (`clear_sent_entries`). The audit log's level can't be changed with an
environment variable, and the log can't be turned off.

### 1.1 Entry contents

| Field | Contents | Personal data? |
|---|---|---|
| `message` | A fixed English description of the event, e.g. "Application submitted" | No |
| `operation` | CREATE / READ / UPDATE / DELETE | No |
| `actor.role` | OWNER (the user handles their own data), USER (the user handles another person's data, e.g. their child's), SYSTEM (the system) | No |
| `actor.uuid` | The logged-in user's uuid. Missing from SYSTEM entries | **Yes**, pseudonymous identifier |
| `actor.ip_address` | The client's IP address. Missing when there is no request (SYSTEM) | **Yes** |
| `target.object_ids` | Ids of the records handled (application, guardian, child or user) | **Yes**, pseudonymous identifiers |
| `target.path` | The request's URL path, which may contain an application or child id | **Yes** (the same identifier as in `object_ids`) |
| `extra.target_type` | application / guardian / dependant / user | No |
| `extra.helsinki_profile_id` | The user's Helsinki-profiili id. Missing from SYSTEM entries | **Yes**, pseudonymous identifier |
| `extra.status` | Always SUCCESS (only successful operations are logged) | No |
| `extra.recipient` | Recipient of a disclosure (vety-data-export-web) | No |
| `extra.request_id` | The request's identifier | No |
| timestamp, `origin`, `environment` | Time and service information | No |

Entries never contain henkilötunnus, names, addresses, contact details or the contents of an application.

### 1.2 Logged events

| Endpoint | Operation | Role | Target | Message |
|---|---|---|---|---|
| `POST /auth/identity/` | READ (UPDATE when the henkilötunnus or Helsinki-profiili id changes) | OWNER | user | "Identity verified" / "Identity updated" |
| `GET /vtj/is_protected_family/` | UPDATE (people fetched from VTJ are saved) | USER | guardians, children | "Guardians saved from VTJ", "Dependants saved from VTJ" |
| `GET /vtj/dependants/` | READ | USER | children | "Dependants listed" |
| `POST /preschool-application-form/for-dependant/<id>/` | CREATE (new application) / READ (existing application) | OWNER | application | "Application created" / "Application opened" |
| `GET /preschool-application-form/<id>/` | READ | OWNER | application | "Application opened" |
| `PUT /preschool-application-form/<id>/` | UPDATE | OWNER | application | "Application saved" / "Application submitted" |
| `GET /preschool-application-form/<id>/pdf/` | READ | OWNER | application | "Application PDF downloaded" |
| `manage.py send_applications_to_vety` | READ (disclosure) | SYSTEM | application | "Application sent to vety-data-export-web" |
| `GET /gdpr-api/v1/profiles/<uuid>` | READ (GDPR data request) | SYSTEM | user | "GDPR data exported" |
| `DELETE /gdpr-api/v1/profiles/<uuid>` | DELETE (GDPR erasure) | SYSTEM | user | "GDPR data deleted" |

Reads through the Django admin are not written to the audit log. That is why the admin is turned off in the test,
staging and production environments (`ADMIN_ENABLED=0`).

## 2. Application log

Implementation: `LOGGING` in `core/settings.py`, formatter `core/log_formatter.py`.

The application writes its logs to the container's stderr, from which Platta collects them. In production each line is a JSON object (`LOG_FORMAT=json`) with the fields `message`, `level`,
`name` (module), `time` and `context` (`request_id`, extra values and the error traceback).

Log levels in production:

| Logger | Level | Variable |
|---|---|---|
| The service's own modules (`authentication`, `core`, `guardian`, `vtj`) | INFO | `VETY_LOG_LEVEL` |
| `django` | WARNING | `DJANGO_LOG_LEVEL` |
| Others (root) | WARNING | `ROOT_LOG_LEVEL` |

In the development, test and staging environments the service's own modules log at DEBUG and Django at INFO. The
code has no DEBUG-level log calls, so this adds no personal data to the logs.

### 2.1 Lines with personal data in normal operation

| Source | Level | Line | Personal data |
|---|---|---|---|
| `vtj/client.py` (`_call`) | INFO | `VTJ query SoSoNimi=<query>, end_user=<id>`, for every VTJ query | **Helsinki-profiili id** (the VTJ query's `Loppukayttaja`, i.e. the person on whose behalf the query is made). The henkilötunnus being queried is not logged. |

### 2.2 Lines with personal data in error cases

| Source | Level | Line | Personal data |
|---|---|---|---|
| `django.request` | WARNING / ERROR | `Not Found: <path>`, `Bad Request: <path>`, `Internal Server Error: <path>` + traceback | The URL path may contain an application or child id, or the user uuid of the GDPR API |
| `authentication/views.py` | WARNING | `Rejected profile API token: <error>` | The token validation error text. Normally no personal data. |
| `authentication/views.py` | ERROR | `Helsinki-profiili error: <error>` | For a response in an unexpected format, the **Helsinki-profiili id** (base64 global id, `authentication/profile.py`). GraphQL errors returned by Helsinki-profiili are logged as they are. |
| `guardian/emails.py` | ERROR | `Confirmation email for application <id> could not be sent` + traceback | **Application id**. The traceback may contain the SMTP server's error message, which includes the **recipient's email address** (e.g. `SMTPRecipientsRefused`). |
| `vtj/views.py` | ERROR | `VTJ error: <error>` | The error message from VTJ or the API Gateway. Normally no personal data. |
| `vtj/sync.py` | WARNING | `Could not fetch address (get_basic_info failed)` + traceback | No personal data |
| `vtj/vtj_types.py` | WARNING | `Could not parse VTJ date value <value>` | A VTJ date value that isn't in the expected format. Depending on the field, it can be a **date of birth**. |
| `manage.py send_applications_to_vety` (stderr) | – | `Application <id>: <error>` | **Application id**. When hki-vety rejects an application (4xx), hki-vety's error message (up to 500 characters) is included, and it may contain values of the application's fields. |


## 3. uWSGI request log

In production the application runs on uWSGI (`.prod/uwsgi.ini`, which includes `uwsgi-base.ini` from the
City-of-Helsinki/python-uwsgi-common repository). uWSGI writes a JSON line for every HTTP request
(`"source": "uwsgi-req"`) to the container's stdout, from which Platta collects it into the same place as the
application log. Health checks (`/healthz`, `/readiness`) are not logged.

| Field | Contents | Personal data? |
|---|---|---|
| `x_forwarded_for` | The client's IP address (and the proxies' addresses) | **Yes** |
| `remote_addr` | The address of the previous proxy (Platta's router) | No |
| `http_user_agent` | The browser's User-Agent | **Yes**, together with the IP address |
| `path` | URL path and query string | **Yes**: the path may contain an application or child id, or a user uuid (GDPR API). The query string has no personal data (only `lang`). |
| `http_referer` | The previous page (a user interface URL) | Normally no |
| `request_id`, `request_method`, `status`, `bytes_sent`, `request_time`, `host`, ... | Technical details of the request | No |

Request and response bodies, cookies and `Authorization` headers are not logged.

## 4. Sentry

Implementation: `sentry_sdk.init` in `core/settings.py`. Sentry is used only if `SENTRY_DSN` is set. This
repository's pipeline settings don't set it. **Fill in whether Sentry is used in production.**

Sending of personal data is restricted:

- `send_default_pii=False`: user details, IP address, cookies and the `Authorization` header are not sent to
  Sentry.
- `max_request_body_size="never"`: request bodies are not sent.
- `include_local_variables=False`: local variables in tracebacks (e.g. SSN values) are not sent.


## 5. Logs of other systems

The following logs are not held by this service, but personal data from this service's operation is recorded in
them:

- **VTJ / Palveluväylä / API Gateway:** every VTJ query sends the henkilötunnus of the person queried
  (`Henkilotunnus`) and the Helsinki-profiili id of the person making the query (`Loppukayttaja`), and both are
  recorded in VTJ's access log.
- **hki-vety (vety-data-export-web):** receiving submitted applications.

