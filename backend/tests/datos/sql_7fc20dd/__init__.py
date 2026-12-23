"""El SQL sobre el puente que retiró la Tarea 12f: `control/{consumo,panel,monitor}.py`, copiados literales de `7fc20dd`.

Solo cambia un import: `panel` toma `resumen` de esta carpeta. Es la referencia de `tests/prueba_orm_vistas.py` y de
`prueba_orm_auth_control.py`: cada función del ORM se compara con la que reemplaza, sobre un `conn` del puente. No se
usa en producción ni se actualiza.
"""
