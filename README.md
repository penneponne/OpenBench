# OpenBench

## Help test Cyfamate (this fork's server)

This fork runs an OpenBench server at https://penneponne.pythonanywhere.com that tests the shogi engine Cyfamate.
Any Windows or Linux x86-64 PC with a recent AVX-512 CPU can work for it, with no account and nothing else to set up.
The engine build needs AVX-512 with VNNI, VBMI and VBMI2: AMD Zen 4 or Zen 5 (Ryzen 7000 / 9000, EPYC 9004 / 9005) or
Intel Ice Lake, Tiger Lake, Rocket Lake, Sapphire Rapids or a newer Xeon. Intel Core 12th gen and later desktop chips have
no AVX-512; on such a CPU the client connects but gets no work.

1. Install Python 3.10 or newer, then run `pip install requests psutil py-cpuinfo cshogi`
   (on Linux, in a venv: `python3 -m venv venv && . venv/bin/activate` first; on Debian or Ubuntu, `sudo apt install python3-venv`
   if the venv cannot be made)
2. Save [Client/client.py](https://raw.githubusercontent.com/penneponne/OpenBench/master/Client/client.py) into an empty folder
3. In that folder, run `python client.py -S https://penneponne.pythonanywhere.com -T 4`

`-T` is the number of CPU threads to give (at least 2). Each thread plays one game at a time and needs about 1.5 GB of RAM. On Linux the engines share the net: about 0.4 GB per thread, plus up to 75 GB while hundreds of engines start (never more than half of the free RAM). With less RAM the worker plays fewer games at once and says so. The net is shared through `/dev/shm`, or through `/tmp/shm` on the disk (1 to 2 GB) where `/dev/shm` is under 3 GB, as in a default Docker container.
On its first run the client downloads the rest of itself from this repository and the engine files (about 420 MB) from the
[cyf-bundle](https://github.com/penneponne/OpenBench/releases/tag/cyf-bundle) release, checking each against its SHA256SUMS.
If the engine fails its benchmark on your machine, the client skips that test and the server logs the error.
Stop it with Ctrl+C. Engine owners publish new builds with `Scripts/make_bundle.py`.

OpenBench is an open-source Chess Engine Testing Framework for UCI engines. OpenBench provides a lightweight interface and client to facilitate running fixed-game tests as well as SPRT tests to benchmark changes to engines for performance and stability. OpenBench supports [Fischer Random Chess](https://en.wikipedia.org/wiki/Chess960).

OpenBench is the primary testing framework used for the development of [Ethereal.](https://github.com/AndyGrant/Ethereal) The primary instance of OpenBench can be found at [http://chess.grantnet.us](http://chess.grantnet.us/). The Primary instance of OpenBench supports development for
[Berserk](https://github.com/jhonnold/berserk), [Bit-Genie](https://github.com/Aryan1508/Bit-Genie), [BlackMarlin](https://github.com/dsekercioglu/blackmarlin), [Demolito](https://github.com/lucasart/Demolito), [Drofa](https://github.com/justNo4b/Drofa), [Ethereal](https://github.com/AndyGrant/Ethereal), [FabChess](https://github.com/fabianvdW/FabChess), [Halogen](https://github.com/KierenP/Halogen), [Igel](https://github.com/vshcherbyna/igel), [Koivisto](https://github.com/Luecx/Koivisto), [Laser](https://github.com/jeffreyan11/laser-chess-engine), [RubiChess](https://github.com/Matthies/RubiChess), [Seer](https://github.com/connormcmonigle/seer-nnue), [Stash](https://github.com/mhouppin/stash-bot), [Weiss](https://github.com/TerjeKir/weiss), [Winter](https://github.com/rosenthj/Winter), and [Zahak](https://github.com/amanjpro/zahak). A dozen or more engines are using their own private, local instances of OpenBench.

You can join OpenBench's [Discord server](https://discord.com/invite/9MVg7fBTpM) to join the discussion, see what developers are working on and talking about, or to find out how you can contribute to the project and become a part of it. OpenBench is heavily inspired by [Fishtest](https://github.com/glinscott/fishtest). The project is powered by the [Django Web Framework](https://www.djangoproject.com/) and [fastchess](https://github.com/Disservin/fastchess).

Documentation for OpenBench is available in the [Wiki](https://github.com/AndyGrant/OpenBench/wiki)
