Matrix PreMiD
=============

A Python script that sets your Matrix presence and status based on native OS-level media sessions (MPRIS). It monitors what you are listening to or watching via D-Bus and instantly pushes it to your Matrix account.

Requirements
------------

* Linux OS with D-Bus and MPRIS support
* ``playerctl`` installed (e.g. ``sudo apt install playerctl`` or ``sudo pacman -S playerctl``)
* Python 3.10+
* A Matrix account and homeserver

Global Installation (Systemd Service)
-------------------------------------

If you want to run this constantly in the background as a Linux service, independent of your cloned repository folder:

1. Clone the repository:

   .. code-block:: bash

      git clone https://github.com/user/matrix-premid
      cd matrix-premid

2. Install the script, systemd user service, and dependencies globally to ``/opt``:

   .. code-block:: bash

      make install

   This creates the directory ``/opt/matrix-premid``, sets up an isolated Python virtual environment exclusively for the service, symlinks the script to ``/usr/local/bin/matrix-premid``, and automatically initializes a systemd user service and config template for your user account.

3. Edit your configuration file at ``~/.config/matrix-premid/config.json`` to add your homeserver and username.

4. Store your Matrix access token in the system keyring, using the service's own Python:

   .. code-block:: bash

      /opt/matrix-premid/venv/bin/python -m keyring set matrix-premid @username:domain.com

5. Start the service. It also starts at every login:

   .. code-block:: bash

      systemctl --user start matrix-premid.service

User Installation
-----------------

Alternatively, you can install the package to your user site-packages:

.. code-block:: bash

   pip install --user .

This will install the ``matrix-premid`` command to your ``~/.local/bin`` (make sure ``~/.local/bin`` is on your ``PATH``).

Basic Usage
-----------

1. **Install dependencies**: ``pip install .`` (or use installation methods above).
2. **Setup configuration**: Create your configuration file at ``~/.config/matrix-premid/config.json``. You can use ``matrix-premid install-service`` to generate a default template, or copy ``config.template.json`` from this repository to that location.
3. **Store credentials**: For security, store your Matrix access token in your system keyring rather than putting it in plain text inside the config file:

   .. code-block:: bash

      python -m keyring set matrix-premid @username:domain.com

   *(Alternatively, for non-interactive setups like CI, you can set the ``access_token`` directly in the ``accounts`` section of ``config.json``).*

4. **Run the script**: ``matrix-premid``

Configuration
-------------

Changes to ``poll_interval``, ``idle_timeout`` and ``providers`` in ``config.json`` apply while the script is running. Changes to ``accounts`` need a restart.

If any setting is invalid, such as a ``regex`` that does not compile, an error is printed and the whole edit is ignored: the previous settings stay in use until the file is fixed. The script does not start with an invalid file.

* ``poll_interval``: Seconds between checks for playing media. Must be greater than 0. A status is sent at most every 2 seconds, or less often if the homeserver limits updates.
* ``idle_timeout``: Seconds before the status is cleared after media is closed part-way. Media that plays to its end keeps its last status until something else plays.
* ``providers``: Rules that recognize a media provider by matching ``regex`` against the title, artist, player name and URL. Set ``enabled`` to ``false`` to hide media that matches. Media that names its provider in none of these fields cannot be recognized.

The settings under ``providers`` replace the built-in ones, so an existing file does not receive improved patterns. In particular, change the ``regex`` for Plex from ``(plex)`` to ``(?<![a-z])plex``, or titles such as "Complex" are treated as Plex.

Upgrading from the ``.env`` Version
-----------------------------------

Earlier versions read ``/opt/matrix-premid/.env`` and ran as a system service. To upgrade:

1. Stop the old service, so that two copies do not run: ``sudo systemctl disable --now matrix-premid.service``
2. Follow the installation steps above, copying ``HOMESERVER``, ``USERNAME`` and ``DEVICE_ID`` to ``homeserver``, ``username`` and ``device_id`` in ``config.json``, and storing ``ACCESS_TOKEN`` in the keyring.
3. Delete ``/opt/matrix-premid/.env``, which contains your access token.

Command-line Options
--------------------

* ``set <message>``: Set a status message once and exit.
* ``daemon`` and ``shutdown``: Start the script in the background, and stop it again.
* ``--config <path>``: Use another configuration file.
* ``--unset`` or ``--clear``: Manually set Matrix presence to ``offline``, clear the status message/account data, and exit.
* ``--debug``: Enable verbose debug logging.
* ``--help``: Show all available options.

Shell Completion
----------------

This script supports bash/zsh completion via ``argcomplete``. To enable it:

1. Install ``argcomplete`` (included in requirements).
2. Register the script:

   .. code-block:: bash

      eval "$(register-python-argcomplete matrix-premid)"

   (Add this to your ``.bashrc`` or ``.zshrc`` for persistence. After ``make install``, the helper is ``/opt/matrix-premid/venv/bin/register-python-argcomplete``.)

Development / Local Running
---------------------------

If you want to run the script locally from the folder (for testing or development) without installing it system-wide:

1. Clone the repository and configure your configuration:

   .. code-block:: bash

      git clone https://github.com/user/matrix-premid
      cd matrix-premid
      mkdir -p ~/.config/matrix-premid
      cp config.template.json ~/.config/matrix-premid/config.json

   Edit the ``~/.config/matrix-premid/config.json`` file to set your Matrix username and homeserver.

2. Install development dependencies:

   .. code-block:: bash

      make init deps

3. Store your Matrix access token in the system keyring:

   .. code-block:: bash

      .venv/bin/python -m keyring set matrix-premid @your_username:homeserver.com

4. Run the script directly:

   .. code-block:: bash

      make run

The script will listen to Linux MPRIS events natively. As long as the script is running, when you play media in a browser or application (like Spotify, VLC, Firefox), your standard Matrix presence and your custom Element status will be instantly updated. When that media is paused, the status shows ``Paused:``. When it plays to its end, the last status stays. When it is closed before that, the status is cleared after ``idle_timeout`` seconds.

Code Quality Tools
------------------

You can format the code using Black:

.. code-block:: bash

   make format

You can lint the code using Flake8:

.. code-block:: bash

   make lint

To clean up cache files, keeping the virtual environment:

.. code-block:: bash

   make clean
