"""Firma del esquema de la base, normalizada desde `pg_catalog`.

`firma(conn, esquema)` describe todo lo que define el esquema del sistema, sin un solo valor de datos:
columnas (tipo con `format_type`, nulabilidad, default con `pg_get_expr`, identidad y generada, en su
orden), restricciones (`pg_get_constraintdef`, con las FK y su `on delete`), índices (`pg_get_indexdef`,
incluidos los parciales, sin el nombre del esquema) y secuencias (tipo, inicio, incremento, límites,
ciclo y la columna dueña). Es determinista: dos esquemas creados con el mismo DDL dan la misma firma,
se llamen como se llamen.

Ignora la tabla `migracion` del migrador viejo, las tablas `django_*` y las de `django.contrib.auth`
(lista exacta: las `auth_sesion`, `auth_bloqueo` y `auth_registro` del sistema sí cuentan).

`diferencias(esperada, actual)` nombra cada diferencia (tabla, columna, restricción, índice o
secuencia) sin valores de datos.
"""
from collections.abc import Iterable

from psycopg.rows import tuple_row

# Tablas que crea `django.contrib.auth`. Lista exacta, nunca un prefijo `auth_`.
TABLAS_AUTH_DJANGO = frozenset({
    "auth_user", "auth_group", "auth_permission",
    "auth_group_permissions", "auth_user_groups", "auth_user_user_permissions",
})
TABLA_MIGRADOR = "migracion"
# Candado de sesión que comparten `adoptar_esquema` y el migrador SQL de la versión anterior (`6853b25`): no cambiarlo.
CANDADO_MIGRACIONES = 0x47454E524543


def ignorada(tabla: str) -> bool:
    return tabla == TABLA_MIGRADOR or tabla.startswith("django_") or tabla in TABLAS_AUTH_DJANGO


def _filas(conn, sql: str, params: tuple = ()) -> list[tuple]:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _sin_esquema(texto: str | None, esquema: str) -> str | None:
    if texto is None:
        return None
    return texto.replace(f'"{esquema}".', "").replace(f"{esquema}.", "")


def tablas(conn, esquema: str) -> list[str]:
    """Tablas del sistema en el esquema (sin las ignoradas), ordenadas."""
    filas = _filas(conn, """
        select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = %s and c.relkind in ('r', 'p') order by c.relname""", (esquema,))
    return [f[0] for f in filas if not ignorada(f[0])]


def firma(conn, esquema: str) -> dict:
    """Firma determinista del esquema. `conn` es una conexión de psycopg 3 (cualquier row_factory)."""
    # Con el esquema como único search_path, pg_get_* no califica los nombres: la firma no depende de
    # cómo se llame el esquema. Se restaura el search_path del llamador al terminar.
    previo = _filas(conn, "select current_setting('search_path')")[0][0]
    _filas(conn, "select set_config('search_path', %s, false)", (_identificador(conn, esquema),))
    try:
        return _firma(conn, esquema)
    finally:
        _filas(conn, "select set_config('search_path', %s, false)", (previo,))


def _identificador(conn, nombre: str) -> str:
    return _filas(conn, "select quote_ident(%s)", (nombre,))[0][0]


def _firma(conn, esquema: str) -> dict:
    nombres = tablas(conn, esquema)
    resultado: dict = {"tablas": {}, "secuencias": {}}
    for tabla in nombres:
        resultado["tablas"][tabla] = {"columnas": {}, "orden": [], "restricciones": {}, "indices": {}}

    for tabla, columna, tipo, no_nulo, default, identidad, generada in _filas(conn, """
            select c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                   pg_get_expr(d.adbin, d.adrelid), a.attidentity, a.attgenerated
            from pg_attribute a
            join pg_class c on c.oid = a.attrelid
            join pg_namespace n on n.oid = c.relnamespace
            left join pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum
            where n.nspname = %s and c.relkind in ('r', 'p') and a.attnum > 0 and not a.attisdropped
            order by c.relname, a.attnum""", (esquema,)):
        if tabla not in resultado["tablas"]:
            continue
        t = resultado["tablas"][tabla]
        t["orden"].append(columna)
        t["columnas"][columna] = {
            "tipo": tipo, "nulo": not no_nulo, "default": _sin_esquema(default, esquema),
            "identidad": identidad or None, "generada": generada or None,
        }

    for tabla, nombre, tipo, definicion in _filas(conn, """
            select c.relname, k.conname, k.contype::text, pg_get_constraintdef(k.oid, true)
            from pg_constraint k
            join pg_class c on c.oid = k.conrelid
            join pg_namespace n on n.oid = c.relnamespace
            where n.nspname = %s
            order by c.relname, k.conname""", (esquema,)):
        if tabla in resultado["tablas"]:
            resultado["tablas"][tabla]["restricciones"][nombre] = {
                "tipo": tipo, "definicion": _sin_esquema(definicion, esquema)}

    for tabla, nombre, definicion in _filas(conn, """
            select t.relname, i.relname, pg_get_indexdef(x.indexrelid)
            from pg_index x
            join pg_class i on i.oid = x.indexrelid
            join pg_class t on t.oid = x.indrelid
            join pg_namespace n on n.oid = t.relnamespace
            where n.nspname = %s
            order by t.relname, i.relname""", (esquema,)):
        if tabla in resultado["tablas"]:
            resultado["tablas"][tabla]["indices"][nombre] = _sin_esquema(definicion, esquema)

    for nombre, tipo, inicio, incremento, minimo, maximo, cache, ciclo, dueno_tabla, dueno_col in _filas(
            conn, """
            select s.relname, format_type(q.seqtypid, null), q.seqstart, q.seqincrement, q.seqmin,
                   q.seqmax, q.seqcache, q.seqcycle, t.relname, a.attname
            from pg_sequence q
            join pg_class s on s.oid = q.seqrelid
            join pg_namespace n on n.oid = s.relnamespace
            left join pg_depend d on d.objid = s.oid and d.classid = 'pg_class'::regclass
                 and d.refclassid = 'pg_class'::regclass and d.deptype in ('a', 'i')
            left join pg_class t on t.oid = d.refobjid
            left join pg_attribute a on a.attrelid = d.refobjid and a.attnum = d.refobjsubid
            where n.nspname = %s
            order by s.relname""", (esquema,)):
        if dueno_tabla is not None and ignorada(dueno_tabla):
            continue
        resultado["secuencias"][nombre] = {
            "tipo": tipo, "inicio": inicio, "incremento": incremento, "minimo": minimo,
            "maximo": maximo, "cache": cache, "ciclo": ciclo,
            "dueno": f"{dueno_tabla}.{dueno_col}" if dueno_tabla else None,
        }
    return resultado


def _comparar_nombres(clase: str, donde: str, esperados: Iterable[str], actuales: Iterable[str]) -> list[str]:
    esperados, actuales = set(esperados), set(actuales)
    salida = [f"{donde}: falta {clase} «{n}»" for n in sorted(esperados - actuales)]
    salida += [f"{donde}: sobra {clase} «{n}»" for n in sorted(actuales - esperados)]
    return salida


def diferencias(esperada: dict, actual: dict) -> list[str]:
    """Lista legible de diferencias de esquema. Vacía si las firmas coinciden. Nunca incluye datos."""
    salida = _comparar_nombres("la tabla", "esquema", esperada["tablas"], actual["tablas"])
    for tabla in sorted(set(esperada["tablas"]) & set(actual["tablas"])):
        e, a = esperada["tablas"][tabla], actual["tablas"][tabla]
        donde = f"tabla «{tabla}»"
        salida += _comparar_nombres("la columna", donde, e["columnas"], a["columnas"])
        for columna in sorted(set(e["columnas"]) & set(a["columnas"])):
            for atributo in ("tipo", "nulo", "default", "identidad", "generada"):
                ve, va = e["columnas"][columna][atributo], a["columnas"][columna][atributo]
                if ve != va:
                    salida.append(f"{donde}, columna «{columna}»: {atributo} esperado {ve!r}, hay {va!r}")
        if set(e["columnas"]) == set(a["columnas"]) and e["orden"] != a["orden"]:
            salida.append(f"{donde}: el orden de las columnas difiere")
        salida += _comparar_nombres("la restricción", donde, e["restricciones"], a["restricciones"])
        for nombre in sorted(set(e["restricciones"]) & set(a["restricciones"])):
            if e["restricciones"][nombre] != a["restricciones"][nombre]:
                salida.append(f"{donde}, restricción «{nombre}»: esperada "
                              f"{e['restricciones'][nombre]['definicion']!r}, hay "
                              f"{a['restricciones'][nombre]['definicion']!r}")
        salida += _comparar_nombres("el índice", donde, e["indices"], a["indices"])
        for nombre in sorted(set(e["indices"]) & set(a["indices"])):
            if e["indices"][nombre] != a["indices"][nombre]:
                salida.append(f"{donde}, índice «{nombre}»: esperado {e['indices'][nombre]!r}, "
                              f"hay {a['indices'][nombre]!r}")
    salida += _comparar_nombres("la secuencia", "esquema", esperada["secuencias"], actual["secuencias"])
    for nombre in sorted(set(esperada["secuencias"]) & set(actual["secuencias"])):
        for atributo, ve in esperada["secuencias"][nombre].items():
            va = actual["secuencias"][nombre][atributo]
            if ve != va:
                salida.append(f"secuencia «{nombre}»: {atributo} esperado {ve!r}, hay {va!r}")
    return salida
