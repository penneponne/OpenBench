from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('OpenBench', '0021_spsa_zscores'),
    ]

    operations = [
        migrations.AlterField(
            model_name='test',
            name='scale_method',
            field=models.CharField(choices=[('DEV', 'DEV'), ('BASE', 'BASE'), ('BOTH', 'BOTH'), ('NONE', 'NONE')], default='BASE', max_length=16),
        ),
    ]
