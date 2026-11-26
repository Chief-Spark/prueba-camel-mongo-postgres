#!/usr/bin/env python3
"""
Diagnóstico de crecimiento de metadata de una tabla Iceberg en S3.

Responde, para una tabla Iceberg cuya ubicación es s3://<bucket>/<prefijo>/:

  1. ¿Cuál es el primer metadata.json y cuál el último?
  2. ¿Cuánto ha crecido el último respecto al primero (bytes, snapshots)?
  3. ¿Cuántos objetos hay en metadata/ por tipo (metadata.json, manifest
     lists, manifests) y cuánto pesan en total?
  4. ¿Cuántos archivos de datos hay por partición y qué tamaño promedio tienen?
  5. ¿Hay reglas de lifecycle del bucket que alcancen la ubicación de la tabla
     (expiración o paso a una clase de almacenamiento que no se lee directo)?

Solo lee. No borra ni modifica nada.

Uso:
  pip install boto3
  python diagnostico_metadata_iceberg.py s3://mi-bucket/warehouse/db/tabla
  python diagnostico_metadata_iceberg.py s3://mi-bucket/warehouse/db/tabla --sin-datos
  python diagnostico_metadata_iceberg.py s3://mi-bucket/warehouse/db/tabla --json salida.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

try:
    import boto3
except ImportError:  # pragma: no cover
    sys.exit("Falta boto3: pip install boto3")


# 00000-<uuid>.metadata.json (Glue / Hive / REST)  |  v1.metadata.json (Hadoop catalog)
RE_METADATA_JSON = re.compile(r"(?:^|/)(?:(\d+)-[0-9a-fA-F-]+|v(\d+))(?:\.gz)?\.metadata\.json(?:\.gz)?$")
RE_MANIFEST_LIST = re.compile(r"(?:^|/)snap-\d+-\d+-[0-9a-fA-F-]+\.avro$")
RE_MANIFEST = re.compile(r"(?:^|/)[0-9a-fA-F-]+-m\d+\.avro$")

# Clases a las que no se puede leer un objeto sin restaurarlo antes.
CLASES_NO_LEIBLES = {"GLACIER", "DEEP_ARCHIVE"}


@dataclass
class Objeto:
    key: str
    size: int
    last_modified: datetime
    storage_class: str


def parse_s3(uri: str) -> tuple[str, str]:
    p = urlparse(uri)
    if p.scheme not in ("s3", "s3a", "s3n") or not p.netloc:
        sys.exit(f"URI no válida: {uri} (se espera s3://bucket/prefijo)")
    return p.netloc, p.path.strip("/")


def listar(s3, bucket: str, prefijo: str) -> list[Objeto]:
    pag = s3.get_paginator("list_objects_v2")
    out: list[Objeto] = []
    for page in pag.paginate(Bucket=bucket, Prefix=prefijo):
        for o in page.get("Contents", []):
            out.append(Objeto(o["Key"], o["Size"], o["LastModified"], o.get("StorageClass", "STANDARD")))
    return out


def version_de(key: str) -> int | None:
    m = RE_METADATA_JSON.search(key)
    if not m:
        return None
    return int(m.group(1) if m.group(1) is not None else m.group(2))


def mb(n: float) -> str:
    if n >= 1024**3:
        return f"{n / 1024**3:,.2f} GB"
    if n >= 1024**2:
        return f"{n / 1024**2:,.2f} MB"
    return f"{n / 1024:,.1f} KB"


def leer_metadata(s3, bucket: str, key: str) -> dict:
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    if key.endswith(".gz"):
        import gzip

        body = gzip.decompress(body)
    return json.loads(body)


def resumen_metadata(md: dict) -> dict:
    snaps = md.get("snapshots") or []
    actual = next((s for s in snaps if s.get("snapshot-id") == md.get("current-snapshot-id")), None)
    summ = (actual or {}).get("summary", {})
    ts = [s.get("timestamp-ms") for s in snaps if s.get("timestamp-ms")]
    return {
        "format_version": md.get("format-version"),
        "snapshots": len(snaps),
        "snapshot_log": len(md.get("snapshot-log") or []),
        "metadata_log": len(md.get("metadata-log") or []),
        "snapshot_mas_viejo": datetime.fromtimestamp(min(ts) / 1000, tz=timezone.utc).isoformat() if ts else None,
        "snapshot_mas_nuevo": datetime.fromtimestamp(max(ts) / 1000, tz=timezone.utc).isoformat() if ts else None,
        "total_data_files": summ.get("total-data-files"),
        "total_records": summ.get("total-records"),
        "total_files_size": summ.get("total-files-size"),
        "properties": {
            k: v
            for k, v in (md.get("properties") or {}).items()
            if k.startswith(("write.metadata", "history.expire", "write.target-file-size", "commit.", "vacuum"))
        },
    }


def particion_de(key: str, prefijo_datos: str) -> str:
    resto = key[len(prefijo_datos):].lstrip("/")
    partes = [p for p in resto.split("/")[:-1] if "=" in p]
    return "/".join(partes) or "(sin partición)"


def revisar_lifecycle(s3, bucket: str, prefijo_tabla: str) -> list[dict]:
    try:
        reglas = s3.get_bucket_lifecycle_configuration(Bucket=bucket).get("Rules", [])
    except s3.exceptions.ClientError as e:  # type: ignore[attr-defined]
        code = e.response.get("Error", {}).get("Code")
        if code == "NoSuchLifecycleConfiguration":
            return []
        return [{"error": f"No se pudo leer el lifecycle: {code}"}]

    hallazgos = []
    for r in reglas:
        if r.get("Status") != "Enabled":
            continue
        f = r.get("Filter", {}) or {}
        pref = f.get("Prefix") or (f.get("And") or {}).get("Prefix") or r.get("Prefix") or ""
        # La regla alcanza la tabla si su prefijo contiene al de la tabla o viceversa.
        if not (prefijo_tabla.startswith(pref) or pref.startswith(prefijo_tabla)):
            continue
        riesgos = []
        if "Expiration" in r and any(k in r["Expiration"] for k in ("Days", "Date")):
            riesgos.append(f"EXPIRA objetos vigentes: {r['Expiration']}")
        for t in r.get("Transitions", []):
            if t.get("StorageClass") in CLASES_NO_LEIBLES:
                riesgos.append(f"pasa a {t['StorageClass']} (no legible sin restaurar): {t}")
            else:
                riesgos.append(f"pasa a {t.get('StorageClass')} (legible, revisar costo de lectura): {t}")
        inocuas = []
        if "NoncurrentVersionExpiration" in r:
            inocuas.append("expira versiones no vigentes (seguro para Iceberg)")
        if "AbortIncompleteMultipartUpload" in r:
            inocuas.append("aborta cargas multiparte incompletas (seguro)")
        hallazgos.append({"id": r.get("ID"), "prefijo": pref, "riesgos": riesgos, "inocuas": inocuas})
    return hallazgos


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ubicacion", help="s3://bucket/ruta/a/la/tabla (la carpeta que contiene data/ y metadata/)")
    ap.add_argument("--sin-datos", action="store_true", help="no listar data/ (más rápido en tablas grandes)")
    ap.add_argument("--sin-lifecycle", action="store_true", help="no leer la configuración de lifecycle del bucket")
    ap.add_argument("--json", help="guardar el resultado completo en este archivo")
    ap.add_argument("--perfil", help="perfil de AWS a usar")
    ap.add_argument("--region", help="región de AWS")
    args = ap.parse_args()

    bucket, prefijo = parse_s3(args.ubicacion)
    sesion = boto3.Session(profile_name=args.perfil, region_name=args.region)
    s3 = sesion.client("s3")
    resultado: dict = {"bucket": bucket, "prefijo": prefijo}

    # ---------- metadata/ ----------
    pref_md = f"{prefijo}/metadata/"
    objs = listar(s3, bucket, pref_md)
    if not objs:
        print(f"No hay objetos en s3://{bucket}/{pref_md}. ¿La ubicación es la de la tabla?", file=sys.stderr)
        return 2

    por_tipo: dict[str, list[Objeto]] = defaultdict(list)
    for o in objs:
        if RE_METADATA_JSON.search(o.key):
            por_tipo["metadata.json"].append(o)
        elif RE_MANIFEST_LIST.search(o.key):
            por_tipo["manifest list (snap-*.avro)"].append(o)
        elif RE_MANIFEST.search(o.key):
            por_tipo["manifest (*-mN.avro)"].append(o)
        else:
            por_tipo["otros"].append(o)

    print(f"\n== s3://{bucket}/{pref_md}")
    print(f"{'tipo':32} {'objetos':>10} {'tamaño total':>14} {'promedio':>12}")
    for tipo, lista in sorted(por_tipo.items()):
        tot = sum(o.size for o in lista)
        print(f"{tipo:32} {len(lista):>10,} {mb(tot):>14} {mb(tot / len(lista)):>12}")
    tot_md = sum(o.size for o in objs)
    print(f"{'TOTAL metadata/':32} {len(objs):>10,} {mb(tot_md):>14}")
    resultado["metadata_por_tipo"] = {
        t: {"objetos": len(l), "bytes": sum(o.size for o in l)} for t, l in por_tipo.items()
    }

    mjs = [(version_de(o.key), o) for o in por_tipo["metadata.json"]]
    mjs.sort(key=lambda x: (x[0] if x[0] is not None else -1, x[1].last_modified))
    if mjs:
        (v0, primero), (vn, ultimo) = mjs[0], mjs[-1]
        print("\n== Primer y último metadata.json")
        for etiqueta, v, o in (("primero", v0, primero), ("último ", vn, ultimo)):
            print(f"{etiqueta}  v{v}  {mb(o.size):>10}  {o.last_modified:%Y-%m-%d %H:%M} UTC  {o.key}")
        dias = max((ultimo.last_modified - primero.last_modified).total_seconds() / 86400, 1e-9)
        commits = (vn or 0) - (v0 or 0)
        print(f"crecimiento: x{ultimo.size / max(primero.size, 1):,.1f} en tamaño "
              f"({mb(primero.size)} -> {mb(ultimo.size)}), {commits:,} commits en {dias:,.1f} días "
              f"(~{commits / dias:,.0f} commits/día, ~{commits / dias / 1440:,.2f} por minuto)")
        if len(mjs) < commits + 1:
            print(f"ojo: hay {len(mjs):,} metadata.json para {commits + 1:,} versiones; Iceberg ya borró "
                  f"versiones viejas (write.metadata.delete-after-commit.enabled) o el primero no es el v0 real.")

        resultado["primer_metadata"] = {"version": v0, "key": primero.key, "bytes": primero.size,
                                        "fecha": primero.last_modified.isoformat()}
        resultado["ultimo_metadata"] = {"version": vn, "key": ultimo.key, "bytes": ultimo.size,
                                        "fecha": ultimo.last_modified.isoformat()}

        print("\n== Contenido (se descargan ambos archivos)")
        for etiqueta, o in (("primero", primero), ("último", ultimo)):
            try:
                r = resumen_metadata(leer_metadata(s3, bucket, o.key))
            except Exception as e:  # noqa: BLE001
                print(f"{etiqueta}: no se pudo leer ({e})")
                continue
            resultado[f"contenido_{'primero' if etiqueta == 'primero' else 'ultimo'}"] = r
            print(f"{etiqueta}: snapshots={r['snapshots']:,}  snapshot-log={r['snapshot_log']:,}  "
                  f"metadata-log={r['metadata_log']:,}  data files vivos={r['total_data_files']}  "
                  f"registros={r['total_records']}")
            print(f"   snapshot más viejo retenido: {r['snapshot_mas_viejo']}  |  más nuevo: {r['snapshot_mas_nuevo']}")
            if etiqueta == "último":
                if r["snapshots"]:
                    print(f"   ~{ultimo.size / r['snapshots']:,.0f} bytes de metadata.json por snapshot retenido")
                print(f"   propiedades relevantes: {json.dumps(r['properties'], ensure_ascii=False) or '{}'}")

        # Cuánto ocupan, sumados, todos los metadata.json (cada commit reescribe el archivo completo).
        suma = sum(o.size for _, o in mjs)
        print(f"\nsuma de todos los metadata.json: {mb(suma)} en {len(mjs):,} archivos")

    # ---------- data/ ----------
    if not args.sin_datos:
        pref_dt = f"{prefijo}/data/"
        datos = [o for o in listar(s3, bucket, pref_dt) if o.key.endswith((".parquet", ".orc", ".avro"))]
        por_part: dict[str, list[Objeto]] = defaultdict(list)
        for o in datos:
            por_part[particion_de(o.key, pref_dt)].append(o)
        print(f"\n== s3://{bucket}/{pref_dt}  ({len(datos):,} archivos, {mb(sum(o.size for o in datos))})")
        print(f"{'partición':40} {'archivos':>9} {'total':>12} {'promedio':>12} {'< 32 MB':>8}")
        filas = []
        for part, lista in sorted(por_part.items()):
            tot = sum(o.size for o in lista)
            chicos = sum(1 for o in lista if o.size < 32 * 1024**2)
            filas.append({"particion": part, "archivos": len(lista), "bytes": tot, "pequenos": chicos})
            print(f"{part[:40]:40} {len(lista):>9,} {mb(tot):>12} {mb(tot / len(lista)):>12} {chicos:>8,}")
        resultado["datos_por_particion"] = filas
        clases = Counter(o.storage_class for o in datos + objs)
        print(f"clases de almacenamiento (data + metadata): {dict(clases)}")
        resultado["clases_almacenamiento"] = dict(clases)
        if any(c in CLASES_NO_LEIBLES for c in clases):
            print("ALERTA: hay archivos de la tabla en GLACIER/DEEP_ARCHIVE. Si alguno sigue referenciado, "
                  "las consultas fallarán al leerlo.")

    # ---------- lifecycle ----------
    if not args.sin_lifecycle:
        print(f"\n== Reglas de lifecycle del bucket que alcanzan s3://{bucket}/{prefijo}/")
        hall = revisar_lifecycle(s3, bucket, prefijo)
        resultado["lifecycle"] = hall
        if not hall:
            print("ninguna")
        for h in hall:
            if "error" in h:
                print(h["error"])
                continue
            marca = "PELIGRO" if any(r.startswith(("EXPIRA", "pasa a GLACIER", "pasa a DEEP")) for r in h["riesgos"]) else "ok"
            print(f"[{marca}] regla '{h['id']}' prefijo='{h['prefijo']}'")
            for r in h["riesgos"]:
                print(f"     - {r}")
            for r in h["inocuas"]:
                print(f"     + {r}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(resultado, fh, ensure_ascii=False, indent=2, default=str)
        print(f"\nresultado guardado en {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
