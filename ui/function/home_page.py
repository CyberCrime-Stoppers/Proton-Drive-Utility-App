import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Adw
import subprocess
import webbrowser


class HomePage:
    """Home page with functional buttons."""

    # --- Links -------------------------------------------------------------
    SITE_LINKS = [
        ("SereneForge .ORG", "https://sereneforge.org"),
        (
            "SereneApps .ORG",
            "https://sereneapps.org/get/info/multiverse/linux/os/pdua/index.html",
        ),
        (
            "SereneRepo .COM",
            "https://www.serenerepo.com/repos/explore/pdua/index.html",
        ),
    ]

    COMMUNITY_LINKS = [
        ("Codeberg - CyberCrime-Stoppers", "https://codeberg.org/CyberCrime-Stoppers"),
        (
            "OpenDesktop - CyberCrime-Stoppers",
            "https://www.opendesktop.org/u/CyberCrime-Stoppers",
        ),
        ("Github - CyberCrime-Stoppers", "https://github.com/CyberCrime-Stoppers/"),
    ]

    def __init__(self, on_navigate=None):
        self.on_navigate = on_navigate

    # --- helpers -----------------------------------------------------------
    @staticmethod
    def _link_button(label, url):
        btn = Gtk.Button(label=label)
        btn.set_size_request(400, -1)
        btn.connect("clicked", lambda *_: webbrowser.open(url))
        return btn

    def build(self, parent_window=None):
        self._parent_window = parent_window

        container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=15,
            valign=Gtk.Align.CENTER,
            halign=Gtk.Align.CENTER,
            margin_top=20,
            margin_bottom=20,
            margin_start=20,
            margin_end=20,
        )

        title = Gtk.Label(
            label="<span size='xx-large' font='ital' weight='bold'>\t \nProton Drive Utility App</span>"
        )
        title.set_use_markup(True)
        container.append(title)

        subtitle = Gtk.Label(
            label="<span size='medium' font='serf' weight='bold'>\nUnOfficial Proton Drive Utility\n</span>"
        )
        subtitle.set_use_markup(True)
        subtitle.add_css_class("dim-label")
        container.append(subtitle)

        # --- Website buttons ----------------------------------------------
        sites_label = Gtk.Label()
        sites_label.set_markup("<span weight='bold'>My Websites</span>")
        container.append(sites_label)

        for label, url in self.SITE_LINKS:
            container.append(self._link_button(label, url))

        # --- Where to find the code / author ------------------------------
        community_label = Gtk.Label()
        community_label.set_markup("<span weight='bold'>\nFind My Code</span>")
        container.append(community_label)

        for label, url in self.COMMUNITY_LINKS:
            container.append(self._link_button(label, url))

        return container
