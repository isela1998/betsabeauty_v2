# Generado a mano (no hay settings.py en este checkout para correr
# makemigrations: está en .gitignore por contener credenciales). Sigue el
# mismo estilo que las migraciones 0001-0004.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('crud', '0004_auto_20260927_2309'),
    ]

    operations = [
        migrations.AddField(
            model_name='sede',
            name='next_invoice_number',
            field=models.PositiveIntegerField(default=1, editable=False, verbose_name='Próx. Nº de factura'),
        ),
        migrations.AddField(
            model_name='sede',
            name='next_budget_number',
            field=models.PositiveIntegerField(default=1, editable=False, verbose_name='Próx. Nº de presupuesto'),
        ),
        migrations.AlterUniqueTogether(
            name='credit',
            unique_together={('client', 'sede')},
        ),
    ]
