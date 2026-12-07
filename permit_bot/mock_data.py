"""Clearly fake records in each city's REAL raw field format, for --mock runs.

Permit numbers start with MOCK- so they can never be mistaken for real ones.
"""

from datetime import date

TODAY = date.today().isoformat() + "T00:00:00.000"

MOCK_ROWS = {
    "nyc": [
        {"job_filing_number": "MOCK-M01984211-I1", "house_no": "350", "street_name": "5TH AVENUE", "borough": "Manhattan",
         "postcode": "10118", "zip": "07030", "initial_cost": "425000", "filing_date": TODAY, "job_type": "Alteration",
         "building_type": "Other", "owner_s_business_name": "MOCK EXAMPLE OWNER LLC",
         "applicant_business_name": "MOCK EXAMPLE ARCHITECTS PLLC", "applicant_professional_title": "RA",
         "mechanical_systems_work_type_": "YES",
         "job_description": "Office interior build-out on 14th floor including new VAV HVAC zones, ductwork and 400A electrical panel upgrade."},
        {"job_filing_number": "MOCK-B01984509-I1", "house_no": "240", "street_name": "KENT AVENUE", "borough": "Brooklyn",
         "postcode": "11249", "initial_cost": "$185,000", "filing_date": TODAY, "job_type": "Alteration CO",
         "building_type": "Other", "owner_s_business_name": "PR",
         "job_description": "Ground-floor restaurant fit-out with kitchen exhaust hood, make-up air unit, new storefront sign."},
        {"job_filing_number": "MOCK-Q00000001-I1", "house_no": "12-34", "street_name": "EXAMPLE STREET", "borough": "Queens",
         "postcode": "11375", "initial_cost": "650000", "filing_date": TODAY, "job_type": "New Building",
         "building_type": "1 Family", "job_description": "New two story one family dwelling."},
        {"job_filing_number": "MOCK-X00000002-I1", "house_no": "1", "street_name": "SMALL JOB PLACE", "borough": "Bronx",
         "postcode": "10451", "initial_cost": "40000", "filing_date": TODAY, "job_type": "Alteration",
         "job_description": "Replace rooftop unit."},
    ],
    "chicago": [
        {"permit_": "MOCK-100000001", "street_number": "1000", "street_direction": "W", "street_name": "EXAMPLE ST",
         "reported_cost": "2400000", "issue_date": TODAY, "permit_type": "PERMIT - NEW CONSTRUCTION",
         "contact_1_type": "OWNER", "contact_1_name": "MOCK DEVELOPMENT LLC",
         "contact_2_type": "CONTRACTOR-GENERAL CONTRACTOR", "contact_2_name": "MOCK BUILDERS INC",
         "work_description": "New 4-story mixed-use building with ground floor retail and 12 dwelling units, rooftop RTUs."},
        {"permit_": "MOCK-100000002", "street_number": "200", "street_direction": "N", "street_name": "SAMPLE AVE",
         "reported_cost": "150000", "issue_date": TODAY, "permit_type": "PERMIT - RENOVATION/ALTERATION",
         "contact_1_type": "SELF CERT ARCHITECT", "contact_1_name": "MOCK DESIGN GROUP",
         "work_description": "Interior renovation of existing office suite, new lighting and partitions. Tear-off and re-roof."},
    ],
}
