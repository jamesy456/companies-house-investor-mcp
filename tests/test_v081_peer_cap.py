import httpx

from test_v07_history import make_service
from v08_helpers import client_for


def test_explicit_peer_resolution_is_capped_before_profile_lookups():
    numbers = [f"{i:08d}" for i in range(1, 1001)]
    lookups = []

    def handler(req):
        number = req.url.path.rsplit("/", 1)[-1]
        lookups.append(number)
        return httpx.Response(200, json={"company_number": number, "company_name": f"PEER {number} LIMITED"})

    service = make_service(client_for(handler))
    peers, _ = service.find_peers(peers=numbers)
    assert lookups == numbers[:40]
    assert [peer["number"] for peer in peers] == numbers[:40]
    assert service.unresolved == [{"input": "960 more peers", "error": "peer list capped at 40 before resolution"}]
