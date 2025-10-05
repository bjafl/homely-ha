TEST_USERNAME = "test@example.com"
TEST_PASSWORD = "password123"
TEST_LOCATION_ID = "550e8400-e29b-41d4-a716-446655440100"
TEST_LOCATION_NAME = "Test Location"
TEST_USER_ID = "10000000-0000-4000-8000-000000000008"

FAKE_TOKEN_RESPONSE = {
    "access_token": "10000000-0000-4000-8000-000000000010",
    "expires_in": 1800,
    "refresh_token": "10000000-0000-4000-8000-000000000003",
    "refresh_expires_in": 1800,
    "token_type": "bearer",
    "not-before-policy": 1618215605,
    "session_state": "10000000-0000-4000-8000-000000000021",
    "scope": "",
}

FAKE_LOCATION = {
    "name": TEST_LOCATION_NAME,
    "locationId": TEST_LOCATION_ID,
    "role": "OWNER",
    "userId": TEST_USER_ID,
    "gatewayserial": "GW123456",
    "partnerCode": 1234,
}

FAKE_LOCATIONS_RESPONSE = [
    FAKE_LOCATION,
    {
        "name": "Another Location",
        "locationId": "10000000-0000-4000-8000-000000000014",
        "role": "ADMIN",
        "userId": TEST_USER_ID,
        "gatewayserial": "GW654321",
        "partnerCode": 1234,
    },
]

FAKE_HOME = {
    "locationId": TEST_LOCATION_ID,
    "gatewayserial": "GW123456",
    "name": TEST_LOCATION_NAME,
    "alarmState": "DISARMED",
    "userRoleAtLocation": "OWNER",
    "devices": [],
}

FAKE_WS_EVENT = {
    "type": "device-state-changed",
    "data": {
        "locationId": "10000000-0000-4000-8000-000000000012",
        "rootLocationId": TEST_LOCATION_ID,
        "gatewayId": "10000000-0000-4000-8000-000000000002",
        "deviceId": "10000000-0000-4000-8000-000000000015",
        "modelId": "98257573-ae4d-4170-a8f2-83f337b4deb2",
        "change": {
            "feature": "diagnostic",
            "stateName": "networklinkstrength",
            "value": 84,
            "lastUpdated": "2025-01-01T07:01:39.181Z",
        },
        "changes": [
            {
                "feature": "diagnostic",
                "stateName": "networklinkstrength",
                "value": 84,
                "lastUpdated": "2025-01-01T07:01:39.181Z",
            }
        ],
        "partnerCode": 1234,
    },
}
