#!/usr/bin/env bash
# Rooktest van de mt-image (ALLEEN ontwikkeling/CI; geen installatiemethode). S-P5-103, B03-044, JLT-27 (deel mt).
#   deploy/mt/smoke-test.sh [image]   (standaard mt:dev)
# Zoals het standaard Custom App-formulier: start als root, zonder --security-opt en zonder --cap-drop. De container
# hangt aan een INTERN netwerk (geen uitgaand verkeer): de app moet zonder download starten en vertalen.
# Controleert: healthy, /healthz, /readyz, zelftest en echte vertaling, models met de sha256 uit MODEL.json, 401 zonder
# en met een fout geheim, 413 vóór auth (Content-Length en chunked, over een echte socket), 513 segmenten -> 422,
# onbekend taalpaar -> 422, elk proces (ook PID 1 en de healthcheck) als 568 zonder capabilities met no_new_privs,
# geheim 0600/568 in een 0700-map en stabiel na herstart, geen geheim en geen tekst in de log, geen torch of
# transformers in de image, één gewijzigde byte of een ontbrekend artefact -> niet ready en geen vertaling, en een
# duidelijke fout bij een verkeerde gebruiker.
set -euo pipefail

IMAGE="${1:-mt:dev}"
WORK="$(mktemp -d)"
NAME="mt-smoke-${WORK##*/}"
VOLUME="$NAME-data"
NETWORK="$NAME-net"
PASS=0
FAIL=0
ZIN="The weather is nice today."
GEHEIME_ZIN="My neighbour Jan lives at number 42."

cleanup() {
  docker rm -fv "$NAME" "$NAME-byte" "$NAME-leeg" "$NAME-uid" "$NAME-568" >/dev/null 2>&1 || true
  docker network rm "$NETWORK" >/dev/null 2>&1 || true
  docker volume rm "$VOLUME" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

ok() { echo "OK   $*"; PASS=$((PASS + 1)); }
nok() { echo "FOUT $*"; FAIL=$((FAIL + 1)); }
check() { if eval "$2"; then ok "$1"; else nok "$1"; fi; }

docker network create --internal "$NETWORK" >/dev/null
docker volume create "$VOLUME" >/dev/null

wait_health() { # container, gewenste status
  for _ in $(seq 1 60); do
    [ "$(docker inspect -f '{{.State.Health.Status}}' "$1" 2>/dev/null || echo weg)" = "$2" ] && return 0
    sleep 2
  done
  docker logs "$1" 2>&1 | tail -20
  return 1
}

# HTTP vanuit een tweede container op het interne netwerk; uitvoer: "<status> <body>"
http() { # container, methode, pad, token|-, body|-
  docker run --rm --network "$NETWORK" --entrypoint python "$IMAGE" -c '
import http.client, sys
naam, methode, pad, token, body = sys.argv[1:]
c = http.client.HTTPConnection(naam, 30470, timeout=60)
h = {"Content-Type": "application/json"}
if token != "-":
    h["Authorization"] = "Bearer " + token
c.request(methode, pad, body=None if body == "-" else body.encode(), headers=h)
r = c.getresponse()
print(r.status, r.read().decode())
' "$@"
}

# ruwe socket: te grote body zonder geheim; drukt de statusregel af
too_large() { # container, chunked|length
  docker run --rm --network "$NETWORK" --entrypoint python "$IMAGE" -c '
import socket, sys
naam, soort = sys.argv[1:]
groot = 1048576 + 1
if soort == "length":
    req = f"POST /translate/v1/batch HTTP/1.1\r\nHost: x\r\nContent-Length: {groot}\r\n\r\n".encode() + b"a" * groot
else:
    stuk = b"a" * 65536
    req = b"POST /translate/v1/batch HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
    req += (f"{len(stuk):x}\r\n".encode() + stuk + b"\r\n") * 17 + b"0\r\n\r\n"
s = socket.create_connection((naam, 30470), timeout=30)
try:
    s.sendall(req)
except OSError:
    pass
print(s.recv(200).split(b"\r\n")[0].decode())
' "$@"
}

batch() { # aantal segmenten, bron, doel, tekst
  python3 -c '
import json, sys
n, src, tgt, tekst = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
print(json.dumps({"model_id": "opus-mt-en-nl", "source_lang": src, "target_lang": tgt,
                  "segments": [{"id": f"s{i}", "text": tekst} for i in range(n)]}))
' "$@"
}

privs_all_568() {
  docker exec "$1" python -c '
import os
me, ok, bad = os.getpid(), 0, 0
leeg = ["0000000000000000"]
for p in filter(str.isdigit, os.listdir("/proc")):
    try:
        lines = open(f"/proc/{p}/status").read().splitlines()
    except OSError:
        continue
    f = {k: v.split() for k, _, v in (ln.partition(":") for ln in lines)}
    ppid = f.get("PPid", ["0"])[0]
    if int(p) == me or int(ppid) == me or (ppid == "0" and p != "1"):
        continue
    good = (f.get("Uid", [""])[:2] == ["568", "568"] and f.get("CapEff") == leeg and f.get("CapPrm") == leeg
            and f.get("CapAmb") == leeg and f.get("CapBnd") == leeg and f.get("NoNewPrivs") == ["1"])
    ok += good
    bad += not good
    if not good:
        print("FOUT proces", p, f.get("Name"), f.get("Uid"), f.get("CapEff"), f.get("CapBnd"), f.get("NoNewPrivs"))
raise SystemExit(0 if ok >= 1 and bad == 0 else 1)
'
}

on_disk() { docker run --rm --network none -v "$VOLUME:/w:ro" --entrypoint "$1" "$IMAGE" "${@:2}"; }
run() { # naam, extra args
  local n="$1"; shift
  docker run -d --name "$n" --network "$NETWORK" -v "$VOLUME:/appdata" --health-interval 2s --health-start-period 60s \
    "$@" "$IMAGE" >/dev/null
}

echo "== 1. start als root op een lege /appdata, intern netwerk (geen uitgaand verkeer)"
run "$NAME"
check "healthcheck wordt healthy (artefact geverifieerd, zelftest, zonder download)" "wait_health $NAME healthy"
check "/healthz geeft 200" "[ \"\$(http $NAME GET /healthz - - | cut -d' ' -f1)\" = 200 ]"
SHA="$(docker run --rm --network none --entrypoint python "$IMAGE" -c 'import json; print(json.load(open("/usr/local/lib/mt/MODEL.json"))["artefact"]["sha256"])')"
check "/readyz geeft 200 met de artefact-sha256 uit MODEL.json" "http $NAME GET /readyz - - | grep -q '^200 .*$SHA'"
check "log meldt 'klaar' met de artefact-sha256" "docker logs $NAME 2>&1 | grep -q \"klaar: model opus-mt-en-nl, artefact $SHA\""
GEHEIM="$(docker exec -u 568 "$NAME" cat /appdata/secrets/mt_api_key)"
check "geheim aangemaakt (minstens 32 tekens)" "[ \${#GEHEIM} -ge 32 ]"
check "geheimenmap 0700/568 en geheim 0600/568" \
  "[ \"\$(on_disk stat -c '%a %u' /w/secrets)\" = '700 568' ] && [ \"\$(on_disk stat -c '%a %u' /w/secrets/mt_api_key)\" = '600 568' ]"
http "$NAME" GET /translate/v1/models "$GEHEIM" - > "$WORK/models.txt"
check "models noemt de sha256 uit MODEL.json, CC-BY-4.0 en int8" \
  "grep -q '^200 ' $WORK/models.txt && grep -q '\"artifact_sha256\": \"$SHA\"' $WORK/models.txt && grep -q 'CC-BY-4.0' $WORK/models.txt && grep -q '\"int8\"' $WORK/models.txt"
http "$NAME" POST /translate/v1/batch "$GEHEIM" "$(batch 2 en nl "$GEHEIME_ZIN")" > "$WORK/vertaling.txt"
check "echte vertaling en->nl (200, niet leeg, niet de bron)" \
  "grep -q '^200 ' $WORK/vertaling.txt && python3 -c 'import json,sys; b=json.loads(open(sys.argv[1]).read().split(\" \",1)[1]); s=b[\"segments\"]; sys.exit(not (len(s)==2 and all(x[\"text\"].strip() and x[\"text\"]!=sys.argv[2] for x in s)))' $WORK/vertaling.txt '$GEHEIME_ZIN'"
check "zonder geheim 401" "http $NAME POST /translate/v1/batch - '$(batch 1 en nl "$ZIN")' | grep -q '^401 .*geen_token'"
check "met een fout geheim 401" "http $NAME GET /translate/v1/models fout-geheim-0123456789-0123456789-01234 - | grep -q '^401 .*ongeldig_token'"
check "te groot (Content-Length) zonder geheim: 413, niet 401" "[ \"\$(too_large $NAME length)\" = 'HTTP/1.1 413 Payload Too Large' ]"
check "te groot (chunked) zonder geheim: 413, niet 401" "[ \"\$(too_large $NAME chunked)\" = 'HTTP/1.1 413 Payload Too Large' ]"
check "513 segmenten geweigerd (422)" "http $NAME POST /translate/v1/batch $GEHEIM '$(batch 513 en nl "$ZIN")' | grep -q '^422 .*validation_error'"
check "onbekend taalpaar 422 language_pair_unsupported" \
  "http $NAME POST /translate/v1/batch $GEHEIM '$(batch 1 de nl "$ZIN")' | grep -q '^422 .*language_pair_unsupported'"
docker logs "$NAME" > "$WORK/log.txt" 2>&1
check "geen geheim en geen vertaaltekst in de log" "! grep -qF -- \"$GEHEIM\" $WORK/log.txt && ! grep -qF -- 'Jan lives' $WORK/log.txt"
check "elk proces (ook PID 1): Uid 568, CapEff/CapPrm/CapAmb/CapBnd 0, NoNewPrivs 1" "privs_all_568 $NAME"
check "PID 1 is de app zelf" "docker exec $NAME python -c 'import sys; c=open(\"/proc/1/cmdline\",\"rb\").read(); sys.exit(b\"mt_app\" not in c)'"
docker exec "$NAME" python /usr/local/lib/mt/healthcheck.py --controle > "$WORK/hc.txt" 2>&1 || true
check "healthcheck apart: na de wissel Uid 568, CapEff 0, CapBnd 0, NoNewPrivs 1" \
  "grep -q '^Uid: 568' $WORK/hc.txt && grep -q '^CapEff: 0000000000000000$' $WORK/hc.txt && grep -q '^CapBnd: 0000000000000000$' $WORK/hc.txt && grep -q '^NoNewPrivs: 1$' $WORK/hc.txt"
check "geen torch en geen transformers in de image (pip list)" \
  "! docker exec $NAME pip list --disable-pip-version-check 2>/dev/null | grep -qiE '^(torch|transformers) '"
check "geen omzettools in de image (site-packages)" \
  "[ -z \"\$(docker exec $NAME sh -c 'ls -d /usr/local/lib/python3.12/site-packages/torch* /usr/local/lib/python3.12/site-packages/transformers* 2>/dev/null')\" ]"
check "NOTICE met naamsvermelding in de image" "docker exec $NAME grep -q 'Helsinki-NLP/opus-mt-en-nl' /usr/local/lib/mt/NOTICE"
check "geen setuid/setgid-bestanden" "[ -z \"\$(docker exec $NAME sh -c 'find / -xdev -perm /6000 -type f 2>/dev/null')\" ]"

echo "== 2. herstart: geheim blijft gelijk"
docker restart -t 20 "$NAME" >/dev/null
check "na herstart weer healthy" "wait_health $NAME healthy"
check "geheim ongewijzigd" "[ \"\$(docker exec -u 568 $NAME cat /appdata/secrets/mt_api_key)\" = \"$GEHEIM\" ]"
check "SIGTERM komt aan bij PID 1" "docker logs $NAME 2>&1 | grep -q 'netjes stoppen'"
docker rm -f "$NAME" >/dev/null

echo "== 3. artefact met één gewijzigde byte: niet ready, geen vertaling"
# MODEL.json en een kopie van het artefact met één omgedraaide bit samen onder /appdata/lib (MT_LIB_DIR)
docker run --rm --network none -v "$VOLUME:/w" --entrypoint sh "$IMAGE" -ec \
  'mkdir -p /w/lib /w/leeg && cp /usr/local/lib/mt/MODEL.json /w/lib/ && cp -r /usr/local/lib/mt/model /w/lib/model
   python -c "
p = \"/w/lib/model/model.bin\"; b = bytearray(open(p, \"rb\").read()); b[len(b) // 2] ^= 1; open(p, \"wb\").write(b)"'
docker run -d --name "$NAME-byte" --network "$NETWORK" -v "$VOLUME:/appdata" -e MT_LIB_DIR=/appdata/lib \
  --health-interval 2s --health-start-period 1s "$IMAGE" >/dev/null
check "niet ready (healthcheck unhealthy)" "wait_health $NAME-byte unhealthy"
check "/readyz 503 met reden model_sha256_afwijkend" "http $NAME-byte GET /readyz - - | grep -q '^503 .*model_sha256_afwijkend'"
GEHEIM2="$(docker exec -u 568 "$NAME-byte" cat /appdata/secrets/mt_api_key)"
check "vertalen geeft 503 engine_unavailable" \
  "http $NAME-byte POST /translate/v1/batch $GEHEIM2 '$(batch 1 en nl "$ZIN")' | grep -q '^503 .*engine_unavailable'"
docker rm -f "$NAME-byte" >/dev/null

echo "== 4. ontbrekend artefact: niet ready"
docker run -d --name "$NAME-leeg" --network "$NETWORK" -v "$VOLUME:/appdata" -e MT_LIB_DIR=/appdata/leeg \
  --health-interval 2s --health-start-period 1s "$IMAGE" >/dev/null
check "/readyz 503 (modelbeschrijving of model ontbreekt)" "wait_health $NAME-leeg unhealthy && http $NAME-leeg GET /readyz - - | grep -qE '^503 .*(modelbeschrijving_ongeldig|model_ontbreekt)'"
docker rm -f "$NAME-leeg" >/dev/null

echo "== 5. start direct als 568 ('Custom User' 568)"
run "$NAME-568" --user 568:568
check "als 568 gestart en healthy" "wait_health $NAME-568 healthy"
docker rm -f "$NAME-568" >/dev/null

echo "== 6. verkeerde gebruiker geeft een duidelijke Nederlandse fout"
docker run -d --name "$NAME-uid" --network "$NETWORK" -v "$VOLUME:/appdata" --user 1000:1000 "$IMAGE" >/dev/null
sleep 3
check "fout 'draait als gebruiker 1000:1000' in de log" "docker logs $NAME-uid 2>&1 | grep -q 'FOUT: de app draait als gebruiker 1000:1000'"
docker rm -f "$NAME-uid" >/dev/null

echo
echo "Resultaat: $PASS goed, $FAIL fout"
[ "$FAIL" -eq 0 ]
