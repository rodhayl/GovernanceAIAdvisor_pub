"""Shared server-rendered web system for every GovernanceAIAdvisor surface."""

from governance_ai.web.components import (  # noqa: F401
    FormBodyError, FormBodyTooLarge, QueryParameterError,
    STANDARD_SECURITY_HEADERS, TableLink, alert_callout, asset_bytes,
    asset_response, breadcrumb, button_link, card, data_table, kpi_grid,
    query_param_dimension, query_param_identity, query_param_int,
    read_form_bytes, read_form_params, reject_duplicate_params, render_csrf_input,
    render_shell, render_table_cell, safe_socket_write, send_http_json,
    send_http_redirect, send_http_response, sparkline_points, status_badge,
)
