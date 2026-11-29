#!/usr/bin/env bash
# Rooktest van de alles-in-één image (ALLEEN ontwikkeling/CI; geen installatiemethode).
#   deploy/allinone/smoke-test.sh [image]   (standaard zoeken-en-persoonlijke-ai:dev)
# Controleert: start als root op een lege /appdata → processen als 568, healthcheck 'healthy', /healthz, /readyz (incl.
# pgvector 0.8.7), pgvector werkt echt (HNSW-index + KNN-zoekvraag), statuspagina 'niet gekoppeld' in Peil, geen PostgreSQL-
# netwerkpoort en socket alleen voor 568, geheimen 0600/568, databasegegevens en geheimen blijven na herstart, harde
# kill én een nieuwe container op dezelfde /appdata (zoals bij een update), start als 568, duidelijke fouten bij
# verkeerde maprechten en een verkeerde gebruiker, dat een alleen-lezen share onder /bronnen NIET wordt aangeraakt, en
# dat de bewaker als root nooit een symbolische koppeling volgt (in /appdata of als socketmap in /tmp).
# Zoals het standaard TrueNAS Custom App-formulier start de test ZONDER '--security-opt no-new-privileges' en ZONDER
# '--cap-drop': de image moet zelf de bounding set legen, naar 568 wisselen en no_new_privs zetten. Voor ELK proces in de
# container, ook PID 1, geldt daarna Uid 568, CapEff/CapPrm/CapAmb 0000000000000000, NoNewPrivs 1 en — bij een start
# als root — CapBnd 0000000000000000 (contract 1.3 §2.2, K3). Alleen 'docker exec'-sessies van buitenaf (PPid 0, zoals
# deze controle zelf en de Docker-healthcheck) tellen niet mee. De healthcheck wordt APART gecontroleerd: hetzelfde
# commando met de controlevlag (--controle) meldt na de wissel Uid 568, CapEff/CapPrm 0, NoNewPrivs 1 (en CapBnd 0 als
# hij als root start).
# De jobcontainer en de Docker-daemon kunnen verschillende bestandssystemen en netwerkruimten hebben.
# Het testvolume en het interne netwerk horen bij deze proef; HTTP wordt vanuit een tweede container getoetst.
set -euo pipefail

IMAGE="${1:-zoeken-en-persoonlijke-ai:dev}"
WORK="$(mktemp -d)"
NAME="sai-smoke-${WORK##*/}"
VOLUME="$NAME-data"
NETWORK="$NAME-net"
PASS=0
FAIL=0

cleanup() {
  docker rm -fv "$NAME" "$NAME-568" "$NAME-bad" "$NAME-uid" "$NAME-link" >/dev/null 2>&1 || true
  docker network rm "$NETWORK" >/dev/null 2>&1 || true
  docker volume rm "$VOLUME" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

docker network create --internal "$NETWORK" >/dev/null
docker volume create "$VOLUME" >/dev/null
# Bind mounts van de submappen worden door dezelfde daemon opgezocht.
DATA="$(docker volume inspect --format '{{.Mountpoint}}' "$VOLUME")"

ok() { echo "OK   $*"; PASS=$((PASS + 1)); }
nok() { echo "FOUT $*"; FAIL=$((FAIL + 1)); }
check() { if eval "$2"; then ok "$1"; else nok "$1"; fi; }

wait_healthy() {
  local c="$1"
  for _ in $(seq 1 60); do
    case "$(docker inspect -f '{{.State.Health.Status}}' "$c" 2>/dev/null || echo weg)" in
      healthy) return 0 ;;
      weg) return 1 ;;
    esac
    sleep 3
  done
  docker logs "$c" | tail -30
  return 1
}

# zonder pipes (pipefail + grep -q geeft anders vals-negatieve SIGPIPE-fouten)
http() {
  docker run --rm --network "$NETWORK" --entrypoint python "$IMAGE" -c '
import httpx, sys
naam, pad, uitvoer = sys.argv[1:]
r = httpx.get(f"http://{naam}:30450{pad}", headers={"Host": "localhost:30450"}, trust_env=False)
if uitvoer == "status":
    print(r.status_code)
else:
    r.raise_for_status()
    print(r.text if uitvoer == "body" else r.headers[uitvoer])
' "$NAME" "$@"
}
http_has() { http "$1" body > "$WORK/http.txt" && grep -q -- "$2" "$WORK/http.txt"; }
log_has() { docker logs "$1" > "$WORK/log.txt" 2>&1; grep -q -- "$2" "$WORK/log.txt"; }
# wacht (hooguit 30 s) tot een melding in de log staat, i.p.v. een vaste slaaptijd
wait_log() { for _ in $(seq 1 30); do log_has "$1" "$2" && return 0; sleep 1; done; docker logs "$1" 2>&1 | tail -10; return 1; }

# Bestanden op de host-map bekijken zoals ze op schijf staan, via een wegwerpcontainer (root in de container,
# alleen-lezen mount). Nodig omdat /appdata/secrets 0700/568 is: de host-gebruiker mag daar terecht niet in.
on_disk() { docker run --rm --network none -v "$VOLUME:/w:ro" --entrypoint "$1" "$IMAGE" "${@:2}"; }
disk_mode() { on_disk stat -c '%a %u' "/w/$1"; }
disk_sum() { on_disk sha256sum "/w/$1" | cut -d' ' -f1; }

# psql in de container als 568 (de enige gebruiker die de unix-socket mag gebruiken)
sql() { local c="$1"; shift; docker exec -u 568 -i "$c" psql -h /tmp/search-ai-pg -U search_ai -d search_ai -v ON_ERROR_STOP=1 -tAq "$@"; }

# pgvector echt gebruiken in de ingebouwde database: HNSW-index bouwen en een KNN-zoekvraag via die index
# (in een transactie die wordt teruggedraaid: er blijft niets achter)
pgvector_works() {
  sql "$1" > "$WORK/vec.txt" 2>&1 <<'SQL' || return 1
BEGIN;
CREATE TABLE rooktest_vec (id int PRIMARY KEY, v vector(3) NOT NULL);
INSERT INTO rooktest_vec SELECT g, ARRAY[random() + 0.01, random(), random()]::vector(3) FROM generate_series(1, 500) g;
INSERT INTO rooktest_vec VALUES (0, '[1,0,0]');
CREATE INDEX rooktest_vec_hnsw ON rooktest_vec USING hnsw (v vector_cosine_ops);
SET LOCAL enable_seqscan = off;
SELECT 'knn=' || id FROM rooktest_vec ORDER BY v <=> '[1,0,0]' LIMIT 1;
EXPLAIN SELECT id FROM rooktest_vec ORDER BY v <=> '[1,0,0]' LIMIT 1;
SELECT 'dims=' || vector_dims('[1,2,3]'::vector);
ROLLBACK;
SQL
  grep -qx 'knn=0' "$WORK/vec.txt" && grep -q 'Index Scan using rooktest_vec_hnsw' "$WORK/vec.txt" \
    && grep -qx 'dims=3' "$WORK/vec.txt"
}

# Contract 1.3 §2.2: elk proces van de container (ook PID 1) als 568 (echte én effectieve uid), zonder effectieve,
# toegestane of ambient capabilities, met no_new_privs en — bij een start als root (2e argument "root") — een lege
# bounding set. Uitgezonderd: 'docker exec'-sessies (PPid 0, behalve PID 1) en hun kinderen.
privs_all_568() {
  docker exec "$1" python -c '
import os, sys
root_start = sys.argv[1] == "root"
me = os.getpid()
ok = bad = 0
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
            and f.get("CapAmb") == leeg and f.get("NoNewPrivs") == ["1"] and (not root_start or f.get("CapBnd") == leeg))
    ok += good
    bad += not good
    if not good:
        print("FOUT proces", p, f.get("Name"), f.get("Uid"), f.get("CapEff"), f.get("CapPrm"), f.get("CapBnd"), f.get("NoNewPrivs"))
raise SystemExit(0 if ok >= 4 and bad == 0 else 1)
' "${2:-root}"
}

# De healthcheck apart (§2.2): hetzelfde commando als de Docker-healthcheck, met de controlevlag
healthcheck_drops_privs() {
  docker exec "$1" python /usr/local/lib/search-ai/healthcheck.py --controle > "$WORK/hc.txt" 2>&1 || { cat "$WORK/hc.txt"; return 1; }
  grep -q '^Uid: 568[[:space:]]568' "$WORK/hc.txt" && grep -q '^CapEff: 0000000000000000$' "$WORK/hc.txt" \
    && grep -q '^CapPrm: 0000000000000000$' "$WORK/hc.txt" && grep -q '^NoNewPrivs: 1$' "$WORK/hc.txt" \
    && { [ "${2:-root}" != root ] || grep -q '^CapBnd: 0000000000000000$' "$WORK/hc.txt"; }
}

# PID 1 is de bewaker zelf (geen dumb-init/tini die als root blijft draaien)
pid1_is_supervisor() {
  docker exec "$1" python -c '
cmd = open("/proc/1/cmdline", "rb").read().split(b"\0")
st = {k: v.split() for k, _, v in (ln.partition(":") for ln in open("/proc/1/status").read().splitlines())}
ok = any(c.endswith(b"supervisor.py") for c in cmd) and st["Uid"][0] == "568" and st["CapEff"] == ["0000000000000000"]
raise SystemExit(0 if ok else 1)
'
}

# PID 1 ruimt verweesde processen op: een achtergrondproces van een exec-sessie wordt kind van PID 1
no_zombies_after_orphan() {
  docker exec -u 568 "$1" sh -c 'sleep 1 & exit 0'
  sleep 6
  docker exec "$1" python -c '
import os
z = []
for p in filter(str.isdigit, os.listdir("/proc")):
    try:
        if open(f"/proc/{p}/stat").read().rsplit(")", 1)[1].split()[0] == "Z":
            z.append(p)
    except OSError:
        pass
raise SystemExit(1 if z else 0)
'
}

# markering in de echte database (service_state) om dataverlies na herstart/nieuwe container te zien
MARKER="rooktest-$$-$RANDOM"
marker_set() { sql "$1" -c "INSERT INTO service_state (key, value, updated_at) VALUES ('rooktest', '{\"m\": \"$MARKER\"}', now())" >/dev/null; }
# querierol (migratie 0004, I14-14-03): bestaat, geen superuser/BYPASSRLS, lid van geen rol, RLS aan op de 4 tabellen;
# als die rol ziet hij zonder sessievariabelen niets en mag hij de zoekgeschiedenis niet lezen
query_role_ok() {
  [ "$(sql "$1" -c "SELECT r.rolsuper::text || r.rolbypassrls::text || (SELECT count(*) FROM pg_auth_members m WHERE m.member = r.oid) FROM pg_roles r WHERE r.rolname = 'search_ai_query'")" = falsefalse0 ] &&
    [ "$(sql "$1" -c "SELECT count(*) FROM pg_class WHERE relrowsecurity AND relname IN ('document_ref', 'chunk', 'embedding', 'transcript_ref')")" = 4 ] &&
    [ "$(docker exec -u 568 "$1" psql -h /tmp/search-ai-pg -U search_ai_query -d search_ai -tAc 'SELECT count(*) FROM document_ref')" = 0 ] &&
    ! docker exec -u 568 "$1" psql -h /tmp/search-ai-pg -U search_ai_query -d search_ai -tAc 'SELECT 1 FROM search_query' >/dev/null 2>&1
}
marker_ok() { [ "$(sql "$1" -c "SELECT value->>'m' FROM service_state WHERE key = 'rooktest'")" = "$MARKER" ]; }

run() { # naam, datamap, extra args (geen --security-opt: dat kan het TrueNAS-formulier ook niet)
  local n="$1" d="$2"; shift 2
  docker run -d --name "$n" --network "$NETWORK" -v "$d:/appdata" \
    --health-interval 3s --health-start-period 60s "$@" "$IMAGE" >/dev/null
}

# 'bad' is van root (0755) zodat 568 er nooit in mag schrijven; 'u1000' is van 1000.
docker run --rm --network none -v "$VOLUME:/w" --entrypoint sh "$IMAGE" -ec '
  mkdir -p /w/root /w/u568 /w/bad /w/u1000 /w/link /w/share/werk
  echo "offerte keuken" > /w/share/werk/offerte.txt
  chown -R 1000:1000 /w/share /w/u1000
  chown 0:0 /w/root /w/bad
  chmod 0755 /w/root /w/bad'
share_state() { on_disk find /w/share -printf '%P %u %g %m %s %T@\n' | sort | sha256sum; }
SHARE_BEFORE="$(share_state)"

echo "== 1. start als root op een root-eigendom-map, met een alleen-lezen share onder /bronnen"
run "$NAME" "$DATA/root" -v "$DATA/share:/bronnen/documenten:ro"
check "healthcheck wordt healthy" "wait_healthy $NAME"
check "/healthz geeft 200" "http_has /healthz '\"status\":\"ok\"'"
check "/readyz geeft ready" "http_has /readyz '\"ready\"'"
check "/readyz meldt pgvector ok" "http_has /readyz '\"pgvector\"'"
check "pgvector 0.8.7 in de ingebouwde database" \
  "[ \"\$(docker exec -u 568 $NAME psql -h /tmp/search-ai-pg -U search_ai -d search_ai -tAc \"SELECT extversion FROM pg_extension WHERE extname='vector'\")\" = '0.8.7' ]"
check "pgvector werkt echt (HNSW-index, KNN via de index, vector_dims)" "pgvector_works $NAME"
check "migraties op de nieuwste revisie (samengestelde bron-sleutels aanwezig)" \
  "[ \"\$(sql $NAME -c \"SELECT count(*) FROM pg_constraint WHERE conname = 'fk_embedding_chunk_id_chunk' AND array_length(conkey, 1) = 2\")\" = 1 ]"
check "querierol met rijbeveiliging na de eerste start (geen superuser, niets zonder context)" "query_role_ok $NAME"
check "statuspagina toont 'niet gekoppeld'" "http_has / 'niet gekoppeld'"
check "statuspagina in Peil 1.1.1 (sjabloon uit de image, sha256 gecontroleerd)" "http_has / 'Peil statuspagina.css 1.1.1'"
check "koppelformulier met verplicht vingerafdrukveld (contract 1.3 §3.7)" "http_has / 'name=\"hub_vingerafdruk\" required'"
check "statuspagina met Referrer-Policy same-origin (contract 1.3 §3.7)" \
  "[ \"\$(http / Referrer-Policy)\" = 'same-origin' ]"
check "statuspagina zonder JavaScript" "http_has / '</html>' && ! grep -qi '<script' $WORK/http.txt"
check "API zonder token geeft 401 unauthorized" \
  "[ \"\$(http /search/v1/sources status)\" = 401 ]"
docker top "$NAME" -eo pid,user,args > "$WORK/ps.txt"
check "procestabel is leesbaar" "[ \"\$(wc -l < $WORK/ps.txt)\" -ge 5 ]"
check "geen enkel proces draait als root, ook PID 1 niet (alleen de Docker-healthcheck start even als root)" \
  "[ -z \"\$(awk 'NR>1 && \$2!=\"568\" && \$2!=\"apps\" && \$0 !~ /healthcheck.py/' $WORK/ps.txt)\" ]"
check "PID 1 is de bewaker zelf, als 568 zonder capabilities (geen root-init)" "pid1_is_supervisor $NAME"
check "postgres, api en worker draaien als 568" \
  "[ \"\$(awk '(\$2==\"568\" || \$2==\"apps\") && /postgres -D|search_ai api|search_ai worker/' $WORK/ps.txt | wc -l)\" -ge 3 ]"
check "elk proces (ook PID 1): Uid 568, CapEff/CapPrm/CapAmb 0, CapBnd 0 en NoNewPrivs 1, zonder --security-opt/--cap-drop" \
  "privs_all_568 $NAME root"
check "healthcheck apart (--controle): na de wissel Uid 568, CapEff/CapPrm 0, CapBnd 0, NoNewPrivs 1" \
  "healthcheck_drops_privs $NAME root"
check "PID 1 ruimt verweesde processen (zombies) op" "no_zombies_after_orphan $NAME"
check "geen netwerkpoort voor PostgreSQL (alleen unix-socket)" \
  "! docker exec $NAME python -c 'import socket;s=socket.socket();s.settimeout(1);s.connect((\"127.0.0.1\",5432))' 2>/dev/null"
check "database-socket alleen voor gebruiker 568 (rechten 0700)" \
  "[ \"\$(docker exec $NAME stat -c '%a %u' /tmp/search-ai-pg/.s.PGSQL.5432)\" = '700 568' ]"
check "andere gebruiker in de container kan de database niet bereiken" \
  "! docker exec -u nobody $NAME psql -h /tmp/search-ai-pg -U search_ai -d search_ai -tAc 'SELECT 1' > $WORK/nobody.txt 2>&1 && grep -q 'Permission denied' $WORK/nobody.txt"
check "secrets-map 0700 en eigenaar 568" "[ \"\$(disk_mode root/secrets)\" = '700 568' ]"
check "back-upmap 0700 en eigenaar 568 (V-085)" "[ \"\$(disk_mode root/backups)\" = '700 568' ]"
check "geheimen 0600 en eigenaar 568" \
  "[ \"\$(disk_mode root/secrets/vault.key)\" = '600 568' ] && [ \"\$(disk_mode root/secrets/identity.ed25519)\" = '600 568' ]"
check "geen lokale ontkoppelcode meer in de app-log (contract 1.3 §3.7)" "! log_has $NAME 'ontkoppelcode'"
check "nog niet gekoppeld: geen hub-link.json" "! on_disk test -e /w/root/secrets/hub-link.json"
check "share wordt als alleen-lezen gemeld" "log_has $NAME 'documenten: alleen-lezen'"
check "share ongewijzigd (eigenaar, rechten, inhoud, tijden)" \
  "[ \"\$(share_state)\" = '$SHARE_BEFORE' ]"
check "geen setuid/setgid-bestanden in de image" \
  "[ -z \"\$(docker exec $NAME sh -c 'find / -xdev -perm /6000 -type f 2>/dev/null')\" ]"
SUM1="$(disk_sum root/secrets/vault.key)" || SUM1=""
check "vault.key leesbaar voor de controle (via container)" "[ \${#SUM1} -eq 64 ]"
check "markering in de database geschreven" "marker_set $NAME && marker_ok $NAME"

echo "== 2. herstart: data en geheimen blijven"
docker restart -t 30 "$NAME" >/dev/null
check "SIGTERM komt aan bij PID 1: netjes gestopt" "log_has $NAME 'netjes stoppen' && log_has $NAME 'gestopt'"
check "na herstart weer healthy" "wait_healthy $NAME"
check "vault.key ongewijzigd na herstart" "[ -n '$SUM1' ] && [ \"\$(disk_sum root/secrets/vault.key)\" = '$SUM1' ]"
check "databasegegevens behouden na herstart" "marker_ok $NAME"

echo "== 3. harde kill (stroomuitval) en opnieuw starten"
docker kill "$NAME" >/dev/null
docker start "$NAME" >/dev/null
check "na harde kill weer healthy" "wait_healthy $NAME"
check "databasegegevens behouden na harde kill" "marker_ok $NAME"
docker rm -f "$NAME" >/dev/null

echo "== 3b. nieuwe container op dezelfde /appdata (zoals TrueNAS bij een update doet)"
run "$NAME" "$DATA/root" -v "$DATA/share:/bronnen/documenten:ro"
check "nieuwe container healthy" "wait_healthy $NAME"
check "databasegegevens behouden in een nieuwe container" "marker_ok $NAME"
check "vault.key ongewijzigd in een nieuwe container" "[ -n '$SUM1' ] && [ \"\$(disk_sum root/secrets/vault.key)\" = '$SUM1' ]"
check "geen nieuwe database aangemaakt (geen 'eerste start' in de log)" "! log_has $NAME 'eerste start: database aanmaken'"
check "querierol met rijbeveiliging ook in de nieuwe container" "query_role_ok $NAME"
docker rm -f "$NAME" >/dev/null

echo "== 4. start direct als 568 op een 568-map"
docker run --rm --network none -v "$VOLUME:/w" --entrypoint sh "$IMAGE" -c 'chown 568:568 /w/u568' >/dev/null
run "$NAME-568" "$DATA/u568" --user 568:568
check "als 568 gestart ('Custom User' 568 in het formulier) en healthy" "wait_healthy $NAME-568"
check "ook dan elk proces: Uid 568, CapEff/CapPrm/CapAmb 0, NoNewPrivs 1 (CapBnd mag de Docker-standaardset zijn)" \
  "privs_all_568 $NAME-568 custom-user"
check "healthcheck apart als Custom User 568: Uid 568, CapEff/CapPrm 0, NoNewPrivs 1" \
  "healthcheck_drops_privs $NAME-568 custom-user"
docker rm -f "$NAME-568" >/dev/null

echo "== 5. verkeerde rechten (568 op een root-dataset) geven een duidelijke Nederlandse fout"
docker run -d --network "$NETWORK" --name "$NAME-bad" -v "$DATA/bad:/appdata" --user 568:568 "$IMAGE" >/dev/null
check "fout 'geen schrijfrechten' in de log" "wait_log $NAME-bad 'FOUT: geen schrijfrechten'"
check "root-dataset niet aangeraakt" "[ \"\$(disk_mode bad)\" = '755 0' ] && [ -z \"\$(on_disk ls -A /w/bad)\" ]"
docker rm -f "$NAME-bad" >/dev/null

echo "== 6. verkeerde gebruiker ('Custom User' 1000) geeft een duidelijke Nederlandse fout, geen initdb-fout"
docker run -d --network "$NETWORK" --name "$NAME-uid" -v "$DATA/u1000:/appdata" --user 1000:1000 "$IMAGE" >/dev/null
check "fout 'draait als gebruiker 1000:1000' in de log" "wait_log $NAME-uid 'FOUT: de app draait als gebruiker 1000:1000'"
check "geen initdb gestart" "! log_has $NAME-uid 'initdb'"
docker rm -f "$NAME-uid" >/dev/null

echo "== 7. symbolische koppelingen: root volgt ze nooit (anders kan 568 root buiten /appdata laten chownen)"
docker run --rm --network none -v "$VOLUME:/w" --entrypoint sh "$IMAGE" -c \
  'chown 0:0 /w/link && chmod 0755 /w/link && ln -s /usr/local/lib /w/link/backups' >/dev/null
docker run -d --network "$NETWORK" --name "$NAME-link" -v "$DATA/link:/appdata" "$IMAGE" >/dev/null
check "link als eigen submap van /appdata geeft een duidelijke Nederlandse fout" \
  "wait_log $NAME-link 'FOUT: /appdata/backups is een symbolische koppeling'"
check "doel van die link niet aangeraakt (blijft van root)" \
  "[ \"\$(docker exec $NAME-link stat -c '%u' /usr/local/lib)\" = 0 ]"
check "geen database aangemaakt bij een geweigerde start" "! log_has $NAME-link 'initdb'"
docker rm -f "$NAME-link" >/dev/null

echo "== 7b. socketmap in /tmp door 568 vervangen door een link, daarna herstarten (root chownt het doel niet)"
run "$NAME" "$DATA/root" -v "$DATA/share:/bronnen/documenten:ro"
check "container healthy vóór de proef" "wait_healthy $NAME"
docker exec -u 568 "$NAME" sh -c 'mv /tmp/search-ai-pg /tmp/search-ai-pg.oud && ln -s /usr/local/lib /tmp/search-ai-pg'
docker restart -t 30 "$NAME" >/dev/null
check "na herstart weer healthy" "wait_healthy $NAME"
check "doel van de link niet aangeraakt (blijft van root)" \
  "[ \"\$(docker exec $NAME stat -c '%u' /usr/local/lib)\" = 0 ]"
check "socketmap is weer een gewone map van 568" \
  "[ \"\$(docker exec $NAME stat -c '%F %u' /tmp/search-ai-pg)\" = 'directory 568' ]"
check "databasegegevens behouden" "marker_ok $NAME"
check "ook daarna elk proces: Uid 568, CapEff/CapPrm/CapAmb 0, CapBnd 0, NoNewPrivs 1" "privs_all_568 $NAME root"
docker rm -f "$NAME" >/dev/null

echo
echo "Resultaat: $PASS geslaagd, $FAIL mislukt"
[ "$FAIL" -eq 0 ]
