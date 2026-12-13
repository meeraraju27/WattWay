"""Fleet-card settlement with the old on-premise energy ERP, which speaks SOAP.

`legacy_erp` is a mock of that system, so the message format can be shown without it.
"""
# Security scan note: we only parse XML that this file built, and `escape` does no parsing.
import xml.etree.ElementTree as ET  # nosec B405
from xml.sax.saxutils import escape  # nosec B406

SOAP = "http://schemas.xmlsoap.org/soap/envelope/"


def build_request(session_id, driver, kwh, amount):
    return (f'<soapenv:Envelope xmlns:soapenv="{SOAP}"><soapenv:Body><SettleCharge>'
            f"<SessionId>{int(session_id)}</SessionId><Driver>{escape(driver)}</Driver>"
            f"<Kwh>{kwh:.2f}</Kwh><AmountINR>{amount:.2f}</AmountINR>"
            "</SettleCharge></soapenv:Body></soapenv:Envelope>")


def legacy_erp(request):
    session_id = ET.fromstring(request).findtext(f"{{{SOAP}}}Body/SettleCharge/SessionId")  # nosec B314
    return (f'<soapenv:Envelope xmlns:soapenv="{SOAP}"><soapenv:Body><SettleChargeResponse>'
            f"<Reference>ERP-{int(session_id):05d}</Reference><Status>ACCEPTED</Status>"
            "</SettleChargeResponse></soapenv:Body></soapenv:Envelope>")


def settle(session_id, driver, kwh, amount):
    request = build_request(session_id, driver, kwh, amount)
    return request, legacy_erp(request)
