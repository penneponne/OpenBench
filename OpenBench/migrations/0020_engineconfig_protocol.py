from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('OpenBench', '0019_test_isa_uarch_regex'),
    ]

    operations = [
        migrations.AddField(
            model_name='engineconfig',
            name='protocol',
            field=models.CharField(default='uci', max_length=8),
        ),
    ]
