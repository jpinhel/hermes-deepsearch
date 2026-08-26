# Deepsearch: what changed in HTTP/3 and QUIC adoption between 2024 and 2026? Cite sources.
Started: 2026-08-23

## Checklist
- [x] SG1: Adoption trajectory: quantify HTTP/3 and QUIC usage/share in 2024 vs 2026 using reputable measurement sources. (COVERED)
- [x] SG2: Standards and protocol changes: identify relevant HTTP/3/QUIC RFCs, extensions, and browser/server/platform support changes between 2024 and 2026. (COVERED)
- [x] SG3: Deployment ecosystem: summarize changes in CDN, cloud, web server, and application-stack support/enablement from 2024 to 2026. (COVERED)
- [x] SG4: Operational/security findings: summarize major performance, reliability, blocking/censorship, and security/abuse considerations that affected adoption in 2024-2026. (COVERED)

## Evolving report

### Adoption trajectory and measurement lenses
- Request-level HTTP/3 adoption appears roughly flat rather than explosively growing from 2024 to 2026. Cloudflare’s 2024 Year in Review reported 20.5% of global web requests using HTTP/3 in 2024, while TechnologyChecker’s Cloudflare Radar-derived 2026 figures put HTTP/3 at 21.11% in Q1 2026, 21.04% in Q2 2026, and 19.84% in July 2026 [4][1].
- HTTP/2 remained the dominant negotiated web protocol and may have strengthened in request share by mid-2026: Cloudflare described HTTP/2 as “nearly half” of web requests in 2024, and the 2026 Cloudflare Radar-derived figures show HTTP/2 at 51.04% in Q1 2026 and 52.27% in July 2026 [4][1].
- QUIC share in 2026 tracks HTTP/3 closely but is slightly higher: TechnologyChecker reports TLS QUIC share around 22.2–22.4% in early 2026 while HTTP/3 request share is around 21% [1].
- Support/adoption depends strongly on denominator. HTTP Archive’s 2024 Web Almanac measured HTTP/3 support via alt-svc at 26% desktop / 28% mobile, while W3Techs reports HTTP/3 used by 40.3% of all websites in August 2026 [3][2]. Actual observed browser-crawl page loads over HTTP/3 were much lower in the 2024 Web Almanac, 7% desktop / 9% mobile, because first-page crawl methodology misses some HTTP/3 discovery/upgrade behavior; the Almanac states real support was closer to 30% [3].
- Discovery mechanisms affected adoption measurement and real negotiation. APNIC’s 2025 QUIC analysis describes Chrome relying primarily on second-use alt-svc signaling while Safari uses DNS HTTPS/SVCB records, meaning first-visit crawls and browser/client mix can change measured HTTP/3/QUIC adoption [5].

### Standards/platform maturity
- The standards baseline did not shift to a new core protocol in 2024-2026: HTTP/3 remains RFC 9114 over QUIC v1, while the active change is around extensions and operational tooling such as multipath QUIC, reliable reset, qlog, QMux, and address discovery [6][7].
- MASQUE, HTTP Datagrams, CONNECT-UDP/IP, and WebTransport pushed QUIC/HTTP/3 beyond page loading toward proxying, tunneling, and browser-exposed low-latency streams/datagrams [8][9][10][12].
- Browser support moved from “available but uneven” to baseline. Can I Use marks HTTP/3 as Baseline since September 2024 and notes Safari 16+ enabled for all users since September 2024; MDN marks WebTransport API Baseline 2026 since March 2026 [11][12].
- Implementations matured but still have backend caveats: NGINX carried HTTP/3/QUIC fixes and hardening in 2026, while curl says HTTP/3 via ngtcp2 is not experimental but quiche remains experimental [13][14].

### Deployment ecosystem
- By 2026, major CDN/cloud edges mostly treat HTTP/3 as a normal edge feature rather than a novelty: Google Cloud Load Balancing/Cloud CDN had support since 2021 and default advertising since 2022; AWS CloudFront exposes HTTP/3 at 410+ edge locations with fallback; Cloudflare offers HTTP/3 across all plans; Fastly positions QUIC/HTTP/3 as a standard modern-protocol capability [15][16][17][18].
- Origin/app-stack deployment remains more conditional than CDN edge deployment. Envoy says downstream HTTP/3 is production-ready but upstream HTTP/3 is alpha, with Alt-Svc, UDP/BPF tuning and fallback considerations; ASP.NET Core/Kestrel fully supports HTTP/3 in .NET 7+ but does not enable it by default and requires HTTPS/MsQuic/platform support [20][21].
- The overall 2024-2026 pattern is edge-heavy normalization: browsers/CDNs increasingly negotiate HTTP/3, while origins, proxies, and app stacks often keep HTTP/1.1/2 fallback and opt-in HTTP/3 paths [16][17][20][21].

### Operational/security factors
- QUIC’s UDP transport and encrypted packets improve handshake latency and reduce TCP head-of-line blocking, but they also make enterprise/security filtering and DDoS handling different from TCP/TLS. Cloudflare describes QUIC flood/reflection risks and notes that encrypted QUIC traffic and UDP semantics make blocking harder [22].
- Censorship and blocking shifted from simple TCP/TLS assumptions to QUIC handshake/migration behavior. QUICstep’s 2025 evaluation shows QUIC connection migration can circumvent a real-world QUIC SNI censor and reports rising connection-migration support, but also says QUIC/migration support remains limited [23].
- Deployment still depends on UDP reachability, Alt-Svc or HTTPS/SVCB discovery, and safe fallback to HTTP/2/TCP; that is why support can rise faster than negotiated request share [3][5][20][21].

### Contradictions
- No direct contradictions found. Differences in adoption figures are methodology differences: W3Techs counts website support/use, HTTP Archive counts crawled browser behavior and support advertisements, Cloudflare Radar counts requests on Cloudflare’s network, and browser support matrices count client capability [1][2][3][4][11].

## Round log
round 1: SG1 · new/redundant ratio ≈ 8/0
round 2: SG2 · new/redundant ratio ≈ 10/2
round 3: SG3 · new/redundant ratio ≈ 8/3
round 4: SG4 · new/redundant ratio ≈ 3/1 (parent supplemental extraction)
