"""Cierra las sesiones de token opaco: desde ahora `auth_sesion.token_hash` guarda `sha256(jti)` del JWT.

Solo SQL, sin cambios en el estado de los modelos (un `AlterField` recrearía las FK como DEFERRABLE). Cada
docente ingresa una vez más después del corte. Revertir no restituye las sesiones: no-op.
"""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("nucleo", "0001_initial")]

    operations = [
        migrations.RunSQL("delete from auth_sesion", reverse_sql=migrations.RunSQL.noop),
    ]
