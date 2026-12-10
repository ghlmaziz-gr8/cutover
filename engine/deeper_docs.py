"""Deeper assessment: plain-language documents built from the discovery findings.

Rule-based and read-only. It reads only the findings the discovery engine already produced, so the
source is not read again. It writes structure (names of screens, tables and roles, counts and tool
names), never a value copied from the code, configuration or fixtures.

Every point names the finding it came from (`basis`) and that finding's `category`, so the API can
hide points a role may not see, the same way it hides findings.
"""
from __future__ import annotations

import cost_model

MAX_NAMES = 12
MAX_SCREENS = 12

LIMITS = [
    "Built only from the discovery findings. The source was not read again for these documents.",
    "Structure only: names of screens, tables and roles, and counts. No value is copied from the code, configuration or data.",
    "Each point names the finding it came from, so a reviewer can check it.",
]


def _finding(report: dict, fid: str) -> dict | None:
    item = (report.get("findings") or {}).get(fid)
    return item if isinstance(item, dict) else None


def _list_finding(report: dict, fid: str) -> list:
    """The list a finding holds as its value, or [] when the finding is absent or holds no list."""
    value = (_finding(report, fid) or {}).get("value")
    return [v for v in value if str(v).strip()] if isinstance(value, list) else []


def _value(report: dict, fid: str) -> dict:
    item = _finding(report, fid)
    value = (item or {}).get("value")
    return value if isinstance(value, dict) else {}


def _list_value(report: dict, fid: str, *keys: str) -> list:
    value = _value(report, fid)
    for key in keys:
        if isinstance(value.get(key), list):
            return value[key]
    return []


def _point(text: str, finding: dict | None, category: str | None = None) -> dict:
    """A point with its basis. `category` is only for points that do not come from one finding."""
    return {
        "text": text,
        "category": (finding or {}).get("category") or category,
        "basis": (finding or {}).get("id"),
    }


def _names(values, limit: int = MAX_NAMES) -> str:
    items = [str(v) for v in (values or []) if str(v).strip()]
    shown = ", ".join(items[:limit])
    if len(items) > limit:
        shown += f" and {len(items) - limit} more"
    return shown


def _count(value: dict, *keys: str) -> int | None:
    for key in keys:
        if isinstance(value.get(key), int):
            return value[key]
    return None


def _business(report: dict) -> list[dict]:
    points = []
    purpose = _finding(report, "app.purpose")
    summary = str(_value(report, "app.purpose").get("summary") or "").strip()
    if summary:
        points.append(_point(f"The project describes itself as: {summary}", purpose))
    roles = _value(report, "ui.roles")
    if roles.get("roles"):
        names = list(roles["roles"].keys())
        points.append(_point(f"Roles named in access rules: {_names(names)}.", _finding(report, "ui.roles")))
    if _finding(report, "ui.client_facing"):
        points.append(_point("The code suggests a portal that outside users, such as patients or clients, use directly.",
                             _finding(report, "ui.client_facing")))
    history = report.get("history") or {}
    if history.get("available"):
        years = history.get("application_age_years")
        commits = history.get("total_commits")
        if years is not None and commits is not None:
            points.append(_point(f"Version history: about {years} years, {commits} commits, last change "
                                 f"{history.get('days_since_last_commit', 0)} days ago.", None, category=None))
    return points


def _systems(report: dict) -> list[dict]:
    points = []
    languages = _finding(report, "stack.languages")
    if languages:
        names = _list_value(report, "stack.languages", "languages", "names")
        points.append(_point(f"Languages detected: {_names(names)}." if names else "Languages are detected in the code.", languages))
    for fid, label in (("runtime.java", "Java version"), ("runtime.spring_boot", "Spring Boot version"), ("stack.frontend", "Frontend framework")):
        item = _finding(report, fid)
        if item:
            version = _value(report, fid).get("version")
            points.append(_point(f"{label}: {version}." if version else f"{label} found in the project files.", item))
    images = _finding(report, "containers.images")
    if images:
        count = _count(_value(report, "containers.images"), "count")
        points.append(_point(f"{count} container image references." if count is not None else "Container images are referenced.", images))
    delivery = _finding(report, "delivery.ci")
    if delivery:
        points.append(_point("Automated build and deploy pipelines are defined in the repository.", delivery))
    infra = _finding(report, "infrastructure.as_code")
    if infra:
        points.append(_point("Infrastructure is defined as code in the repository.", infra))
    return points


def _tables(report: dict) -> tuple[int | None, str | None]:
    """The table count the documents and the cost estimate use, and the finding it comes from. The best source wins:
    the client's own database metadata, then CREATE TABLE in SQL scripts, then table names used in legacy code."""
    if _finding(report, "data.database_metadata"):
        return _count(_value(report, "data.database_metadata"), "tables"), "data.database_metadata"
    if _finding(report, "data.tables") and (_count(_value(report, "data.tables"), "count") or 0) > 0:
        return _count(_value(report, "data.tables"), "count"), "data.tables"
    if _finding(report, "data.tables_in_code"):
        return _count(_value(report, "data.tables_in_code"), "count"), "data.tables_in_code"
    if _finding(report, "data.tables"):
        return 0, "data.tables"
    return None, None


def _data(report: dict) -> list[dict]:
    points = []
    metadata = _finding(report, "data.database_metadata")
    if metadata:
        value = _value(report, "data.database_metadata")
        names = _names(value.get("table_names") or [])
        text = f"{value.get('tables', 0)} tables in the client's database, with {value.get('fields', 0)} fields in total"
        points.append(_point(f"{text}: {names}." if names else f"{text}.", metadata))
    tables = _finding(report, "data.tables")
    if tables:
        value = _value(report, "data.tables")
        count = _count(value, "count")
        names = _names(value.get("names") or [])
        text = f"{count} tables in the SQL scripts" if count is not None else "Tables in the SQL scripts"
        points.append(_point(f"{text}: {names}." if names else f"{text}.", tables))
    in_code = _finding(report, "data.tables_in_code")
    if in_code:
        value = _value(report, "data.tables_in_code")
        names = _names(value.get("names") or [])
        text = f"{value.get('count', 0)} tables are used in SQL in the legacy code, and the database itself was not opened"
        points.append(_point(f"{text}: {names}." if names else f"{text}.", in_code))
    engines = _finding(report, "data.database_engines")
    if engines:
        names = _list_value(report, "data.database_engines", "engines", "names")
        points.append(_point(f"Database engines referenced: {_names(names)}." if names else "Database engines are referenced.", engines))
    migrations = _finding(report, "data.migrations")
    if migrations:
        tool = _value(report, "data.migrations").get("tool")
        if tool and tool != "none found":
            points.append(_point(f"Schema changes are managed with {tool}.", migrations))
        else:
            points.append(_point("No schema migration tool was found.", migrations))
    entities = _finding(report, "data.entities")
    if entities:
        count = _count(_value(report, "data.entities"), "count")
        points.append(_point(f"{count} JPA entities map to database tables." if count is not None else "Persistent entities map to database tables.", entities))
    return points


def _workflows(report: dict) -> list[dict]:
    points = []
    screens = _finding(report, "ui.screens")
    for screen in (_value(report, "ui.screens").get("screens") or [])[:MAX_SCREENS]:
        if not isinstance(screen, dict) or not screen.get("name"):
            continue
        parts = []
        for key, label in (("forms", "forms"), ("inputs", "inputs"), ("buttons", "buttons"), ("tables", "tables")):
            if screen.get(key):
                parts.append(f"{screen[key]} {label}")
        detail = ", ".join(parts) if parts else "no forms or buttons found"
        points.append(_point(f"Screen \"{screen['name']}\": {detail}.", screens))
    endpoints = _finding(report, "ui.endpoints")
    if endpoints:
        count = _count(_value(report, "ui.endpoints"), "count")
        points.append(_point(f"{count} endpoints are declared in the controllers, so users reach these actions through the screens."
                             if count is not None else "Endpoints declared in the controllers connect the screens to the services.", endpoints))
    return points


IAC_COUNT_KEYS = ("terraform_files", "bicep_files", "helm_charts", "cloudformation_templates", "kubernetes_manifests")


def _architecture(report: dict) -> dict:
    """The layers the diagram draws. A layer is added only when the code shows it, so a finding that
    reports "none found" never puts its layer on the diagram."""
    layers = []
    roles = _value(report, "ui.roles").get("roles") or {}
    role_names = [str(r) for r in roles] if roles else _list_finding(report, "security.roles")
    if role_names:
        basis = "ui.roles" if roles else "security.roles"
        layers.append({"layer": "Users", "detail": _names(role_names, 6), "category": "ui_portal", "basis": basis})
    screens = _finding(report, "ui.screens")
    screen_count = (screens or {}).get("value")
    if isinstance(screen_count, int) and not isinstance(screen_count, bool) and screen_count > 0:
        layers.append({"layer": "Screens", "detail": f"{screen_count} screens", "category": "ui_portal", "basis": "ui.screens"})
    # The endpoint finding carries its annotation count and controller count; it does not carry a "count" key.
    endpoint_value = _value(report, "ui.endpoints")
    endpoints = _count(endpoint_value, "endpoint_annotations")
    controllers = _count(endpoint_value, "controllers")
    if endpoints and _finding(report, "ui.endpoints"):
        detail = f"{endpoints} endpoints"
        if controllers is not None:
            detail += f" in {controllers} controllers"
        services = [str(n) for n in (endpoint_value.get("names") or []) if str(n).strip()]
        layers.append({"layer": "Services", "detail": detail, "category": "ui_portal", "basis": "ui.endpoints",
                       "items": services[:MAX_NAMES] + ([f"and {len(services) - MAX_NAMES} more"] if len(services) > MAX_NAMES else [])})
    tables, table_basis = _tables(report)
    if tables is not None and table_basis:
        layers.append({"layer": "Data", "detail": f"{tables} tables", "category": "data", "basis": table_basis})
    hosting = []
    iac = _value(report, "infrastructure.as_code")
    has_iac = any(isinstance(iac.get(k), int) and iac.get(k) > 0 for k in IAC_COUNT_KEYS)
    if has_iac:
        hosting.append("infrastructure as code")
    if _list_finding(report, "containers.images"):
        hosting.append("containers")
    if hosting:
        layers.append({"layer": "Hosting", "detail": " and ".join(hosting), "category": "infrastructure",
                       "basis": "infrastructure.as_code" if has_iac else "containers.images"})
    return {"layers": layers}


def _proposal(pid: str, title: str, effort: str, summary: str, tradeoffs: list[str], points: list[str], basis: list[str], categories: list[str]) -> dict:
    return {"id": pid, "title": title, "effort": effort, "summary": summary, "tradeoffs": tradeoffs,
            "points": points, "basis": basis, "categories": categories}


def modernize(report: dict) -> list[dict]:
    """Three future-state proposals for the application, built from the findings. Each is for review,
    not a decision. Costs are estimates from the published rates in cost_rates.json (Google Cloud only).
    Each lists the findings it relies on and the categories they come from."""
    containers = _finding(report, "containers.images")
    ci = _finding(report, "delivery.ci")
    iac = _finding(report, "infrastructure.as_code")
    table_count, table_basis = _tables(report)
    tables = _finding(report, table_basis) if table_basis else None

    keep_points = []
    keep_basis = []
    if containers:
        keep_points.append("Pin the container images to fixed versions, so a rebuild gives the same result.")
        keep_basis.append("containers.images")
    if ci:
        keep_points.append("Keep the existing pipeline and add a test step that must pass before a deploy.")
        keep_basis.append("delivery.ci")
    else:
        keep_points.append("No pipeline was found in the repository. Add one that builds and tests every change.")
    keep = _proposal(
        "keep", "Keep the current platform and tighten it", "low",
        "Leave the application where it runs now, and fix the gaps the findings show.",
        ["Lowest change and risk. The team keeps the skills it has.",
         "The limits of the current hosting remain."],
        keep_points, keep_basis, [f["category"] for f in (containers, ci) if f] or [],
    )

    container_points = [
        "Package each part of the application as a container image, built the same way every time.",
    ]
    container_basis = []
    if containers:
        container_points.append("Start from the container images the code already references.")
        container_basis.append("containers.images")
    if iac:
        container_points.append("Describe the environments in the infrastructure code that already exists.")
        container_basis.append("infrastructure.as_code")
    if ci:
        container_basis.append("delivery.ci")
    containerize = _proposal(
        "containerize", "Package the application in containers and automate delivery", "medium",
        "Make builds and deploys repeatable across environments.",
        ["Repeatable builds and deploys. Easier to move later.",
         "Needs container skills and a registry to hold the images."],
        container_points, container_basis, [f["category"] for f in (containers, ci, iac) if f] or [],
    )

    if table_count == 0:
        managed_summary = ("No database tables were found in the SQL scripts, so a managed database may not be needed. "
                           "Confirm how the application stores its data before choosing this option.")
    elif table_count == 1:
        managed_summary = "Use a managed database for the 1 table, and managed hosting for the application."
    elif table_count is not None:
        managed_summary = f"Use a managed database for the {table_count} tables, and managed hosting for the application."
    else:
        managed_summary = "Use a managed database and managed hosting for the application."
    managed_points = [managed_summary]
    managed_basis = []
    if table_basis:
        managed_basis.append(table_basis)
        if table_basis == "data.tables_in_code":
            managed_points.append("The table count comes from SQL in the code, not from the database. Confirm it with the database's own metadata.")
    if iac:
        managed_points.append("Build on the infrastructure code that already exists, so the cloud set-up is written down.")
        managed_basis.append("infrastructure.as_code")
    managed = _proposal(
        "managed", "Move the database and hosting to managed cloud services", "high",
        "Let the cloud provider run backups, scaling and patching.",
        ["Less to run and patch. Backups and scaling come from the provider.",
         "Needs the cloud choice and intake first, and a planned data migration."],
        managed_points, managed_basis, [f["category"] for f in (tables, iac) if f] or [],
    )
    rates = cost_model.load_rates()
    containerize["points"] += cost_model.cost_points(rates, "containerize")
    managed["points"] += cost_model.cost_points(rates, "managed", table_count)
    return [keep, containerize, managed]


def build(report: dict) -> dict:
    """The deeper assessment for one discovery report: four sections, an architecture overview, and the limits."""
    sections = [
        {"id": "business", "title": "Business: what the application does", "points": _business(report)},
        {"id": "systems", "title": "Systems: technology and delivery", "points": _systems(report)},
        {"id": "data", "title": "Data: what is stored", "points": _data(report)},
        {"id": "workflows", "title": "Workflows: screens and actions", "points": _workflows(report)},
    ]
    return {"sections": sections, "architecture": _architecture(report), "modernize": modernize(report), "limits": LIMITS}
