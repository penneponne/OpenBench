from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('OpenBench', '0020_engineconfig_protocol'),
    ]

    operations = [
        migrations.AddField(
            model_name='spsarun',
            name='r2sum',
            field=models.FloatField(default=0.0),
        ),
        migrations.AddField(
            model_name='spsaparameter',
            name='zsum',
            field=models.FloatField(default=0.0),
        ),
    ]
