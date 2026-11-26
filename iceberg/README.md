# Iceberg: crecimiento de metadata, archivos pequeños y lifecycle de S3

Notas y herramienta para la tabla Iceberg que escribe el job de Flink desde Kafka
(≈ 8 registros/s, ≈ 600 registros por parquet, ≈ 900 archivos por día por partición,
metadata en la versión ~10.197 a una semana de salir a producción).

## 1. ¿Cuál es el primer metadata.json y cuánto creció respecto al último?

Se responde con `diagnostico_metadata_iceberg.py` (solo lee, no borra nada):

```bash
pip install boto3
python iceberg/diagnostico_metadata_iceberg.py s3://<bucket>/<ruta>/<tabla> --json diagnostico.json
# en tablas muy grandes, primero sin listar data/:
python iceberg/diagnostico_metadata_iceberg.py s3://<bucket>/<ruta>/<tabla> --sin-datos
```

La ruta es la carpeta de la tabla, la que contiene `data/` y `metadata/`
(en Glue: `aws glue get-table --database-name <db> --name <tabla> --query Table.StorageDescriptor.Location`).

Entrega:

| Sección | Qué dice |
|---|---|
| `metadata/` por tipo | cuántos `*.metadata.json`, manifest lists (`snap-*.avro`) y manifests (`*-mN.avro`) hay y cuánto pesan |
| Primer y último `metadata.json` | versión, tamaño, fecha, factor de crecimiento, commits por día y por minuto |
| Contenido | snapshots retenidos en cada uno, bytes por snapshot, archivos de datos vivos y propiedades de mantenimiento de la tabla |
| Suma de todos los `metadata.json` | lo que ya cuesta tener todas las versiones guardadas |
| `data/` por partición | archivos, tamaño promedio y cuántos pesan menos de 32 MB |
| Lifecycle | reglas del bucket que alcanzan la tabla, marcadas `PELIGRO` si expiran objetos o los pasan a Glacier Flexible / Deep Archive |

Atajo sin Python, solo para ubicar el primero y el último:

```bash
aws s3 ls s3://<bucket>/<ruta>/<tabla>/metadata/ | grep 'metadata.json$' | sort -k4 | sed -n '1p;$p'
```

(Los nombres son `NNNNN-<uuid>.metadata.json`; el número de 5 dígitos es la versión, por eso ordenar por nombre funciona.)

## 2. Por qué crece así

- **Un commit por checkpoint.** Flink confirma en Iceberg en cada checkpoint. 10.197 versiones en ~7 días
  son ~1.450 por día, es decir, un commit por minuto aproximadamente. Cada commit:
  - escribe al menos un parquet nuevo por partición y por subtarea (de ahí los archivos de 150 KB),
  - crea un snapshot, una manifest list y un manifest,
  - **reescribe completo** un `metadata.json` nuevo.
- **El metadata.json carga con todos los snapshots no expirados.** Si nunca se corre `expire_snapshots`
  (o `VACUUM` en Athena), cada versión trae la lista entera de snapshots anteriores. Su tamaño crece lineal
  con el número de commits, y lo que ocupan todas las versiones juntas crece con el cuadrado.

Orden de magnitud, suponiendo ~1 KB por snapshot dentro del JSON (el script mide el valor real):

| Momento | Snapshots retenidos | Tamaño de cada metadata.json | Suma de todas las versiones si no se borran |
|---|---|---|---|
| Hoy (~7 días) | ~10.000 | ~10 MB | ~50 GB |
| 90 días | ~130.000 | ~130 MB, reescrito cada minuto | ~8 TB |

Mucho antes de llegar a 90 días el commit de Flink se vuelve lento (leer y reescribir el JSON cada minuto),
los checkpoints empiezan a vencerse y la planeación de consultas en Athena/Spark se degrada.

## 3. El temor real: que el lifecycle de S3 corrompa la tabla

Un lifecycle de S3 decide por **antigüedad del objeto**, no por si Iceberg lo sigue usando. En Iceberg
un archivo viejo puede estar vigente:

- Un parquet escrito el 19 de noviembre sigue en el snapshot actual hasta que Iceberg lo reemplace
  (compactación) o lo borre (delete + expiración). Si el lifecycle lo borra a los 90 días, la tabla lo
  sigue listando y la consulta falla con `NoSuchKey` / `FileNotFoundException`.
- Después de un `OPTIMIZE`, el archivo compactado es nuevo, pero los datos que tiene son del 19. El
  lifecycle no "ve" que esos datos ya deberían salir; los borrará 90 días después de la compactación.
- En `metadata/` es peor: manifests escritos en los primeros commits pueden seguir referenciados desde la
  manifest list del snapshot actual. Si el lifecycle borra uno, no se cae una partición: se cae **la tabla entera**.
- Pasar a **Glacier Flexible Retrieval o Deep Archive** tiene el mismo efecto para las consultas: el objeto
  existe pero no se puede leer sin restaurarlo. Standard-IA, Glacier Instant Retrieval e
  Intelligent-Tiering (sin los niveles de archivo) sí se leen directo; solo cambian costos.

**Regla:** ninguna regla de lifecycle con `Expiration` ni con transición a Glacier Flexible / Deep Archive
debe alcanzar el prefijo de la tabla (ni `data/` ni `metadata/`). Lo único seguro ahí es
`AbortIncompleteMultipartUpload` y, si el bucket tiene versionamiento, `NoncurrentVersionExpiration`.

La retención de 3 meses se hace **con Iceberg**, que sabe qué está vigente y borra los archivos él mismo.

## 4. Plan de mantenimiento (en este orden)

El orden importa: si se expira antes de compactar, los archivos pequeños siguen referenciados por los
snapshots viejos; si se borran huérfanos sin margen, se pueden borrar archivos que Flink está a punto de confirmar.

### 4.1 Bajar la causa en Flink
- Subir el intervalo de checkpoint de ~1 min a 5-10 min: divide entre 5-10 los commits, los snapshots y los archivos.
  El costo es latencia de llegada a la tabla.
- `write.distribution-mode=hash` para que cada partición la escriba una sola subtarea.

### 4.2 Propiedades de la tabla
```sql
-- Spark / Flink SQL
ALTER TABLE <db>.<tabla> SET TBLPROPERTIES (
  'write.metadata.delete-after-commit.enabled' = 'true',  -- Iceberg borra metadata.json viejos en cada commit
  'write.metadata.previous-versions-max'       = '100',
  'write.target-file-size-bytes'               = '268435456',
  'history.expire.max-snapshot-age-ms'         = '259200000',  -- 3 días
  'history.expire.min-snapshots-to-keep'       = '50'
);
```
En Athena las equivalentes son `vacuum_max_snapshot_age_seconds`, `vacuum_min_snapshots_to_keep` y
`vacuum_max_metadata_files_to_keep`.

### 4.3 Tarea diaria (Spark con el catálogo de Glue, o Athena)

| Paso | Spark | Athena |
|---|---|---|
| 1. Compactar particiones cerradas (no la de hoy, para no chocar con Flink) | `CALL glue.system.rewrite_data_files(table => '<db>.<tabla>', where => "dt < current_date()", options => map('partial-progress.enabled','true'))` | `OPTIMIZE <db>.<tabla> REWRITE DATA USING BIN_PACK WHERE dt < current_date` |
| 2. Retención de 3 meses (borra particiones completas, solo toca metadata) | `DELETE FROM glue.<db>.<tabla> WHERE dt < date_sub(current_date(), 90)` | `DELETE FROM <db>.<tabla> WHERE dt < current_date - interval '90' day` |
| 3. Expirar snapshots (aquí se borran de verdad los parquet pequeños y los de más de 90 días) | `CALL glue.system.expire_snapshots(table => '<db>.<tabla>', older_than => TIMESTAMP '<hoy - 3 días>', retain_last => 50)` | `VACUUM <db>.<tabla>` |
| 4. Compactar manifests | `CALL glue.system.rewrite_manifests('<db>.<tabla>')` | sin equivalente directo; correrlo con Spark si la manifest list sigue grande |
| 5. Huérfanos, con margen de días | `CALL glue.system.remove_orphan_files(table => '<db>.<tabla>', older_than => TIMESTAMP '<hoy - 3 días>')` | (lo cubre `VACUUM`) |

Tras el primer ciclo, el `metadata.json` vuelve a pesar KB y el número de archivos por partición pasa de
cientos a unos pocos de 128-512 MB. Volver a correr el diagnóstico para comparar.

### 4.4 Antes de tocar nada en producción
1. Correr el diagnóstico y guardar `diagnostico.json` como línea base.
2. Revisar la sección de lifecycle; si hay `PELIGRO` sobre la tabla, deshabilitar esa regla primero.
3. Probar el ciclo de mantenimiento en una copia de la tabla (`CREATE TABLE ... AS SELECT` o un snapshot
   de prueba) y medir cuánto tarda la primera compactación, que es la pesada.
