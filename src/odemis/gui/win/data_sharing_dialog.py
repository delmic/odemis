# -*- coding: utf-8 -*-
"""
Copyright © 2026 Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the
terms of the GNU General Public License version 2 as published by the Free
Software Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with
Odemis. If not, see http://www.gnu.org/licenses/.
"""

from typing import List, Optional, Tuple

import wx

from odemis.util import telemetry
from odemis.util.datacollector import DataCollector

# Microscope roles which support the acquisition analytics (DataCollector)
ACQUISITION_ANALYTICS_ROLES = ("meteor", "mimas")


def has_acquisition_analytics(role: Optional[str]) -> bool:
    """
    :param role: the microscope role.
    :returns: True if the acquisition analytics are supported on such microscope.
    """
    return role in ACQUISITION_ANALYTICS_ROLES


def get_consent_status(current: bool, default: bool) -> str:
    """
    :param current: the consent currently applied.
    :param default: the consent set by the organization.
    :returns: the status, as shown to the user (eg in the menu).
    """
    state = "Enabled" if current else "Disabled"
    return state if current == default else state + " for the session"


class DataSharingDialog(wx.Dialog):
    """
    Dialog to choose the data sharing settings for the current session.
    It has no button: closing the window saves the selection.
    It always shows the telemetry settings, and the acquisition analytics settings only
    for the microscopes which support them.
    """

    WIDTH = 940  # px, total width of the window
    MARGIN = 32  # px, margin all around the content

    def __init__(self, parent: wx.Window, data_collector: DataCollector, role: Optional[str]):
        """
        :param parent: The parent window.
        :param data_collector: The data collector, whose temporary consent is set on close.
          Only used if the acquisition analytics are supported for the role.
        :param role: The microscope role, used to decide whether the acquisition analytics
          settings are shown, and the examples relevant to the system.
        """
        super().__init__(parent, title="Data sharing")
        self._data_collector = data_collector
        self._show_analytics = has_acquisition_analytics(role)

        # Content in an inner sizer, to have the margin all around
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Telemetry
        tel_default = telemetry.get_consent_default()
        self._telemetry_radios = self._add_section(
            sizer,
            "Telemetry",
            "Basic operational status. For example: software version and installed components; "
            "operating system name and version; on/off and uptime timestamps; hardware status "
            "codes (e.g. stage, detector, or vacuum system state); and error log entries. "
            "Logs may incidentally contain a user-defined file path, but personal identifiers "
            "(e.g. usernames) are stripped from such paths before transmission. Data is stored "
            "securely on EU servers and never shared with third parties.",
            tel_default,
            telemetry.get_consent(),
            "Enabled for the session (until closing the Odemis window)",
        )

        # Acquisition analytics
        self._radios: List[Tuple[bool, wx.RadioButton]] = []
        if self._show_analytics:
            sizer.AddSpacer(20)
            self._radios = self._add_section(
                sizer,
                "Acquisition analytics",
                "Selected acquisition-related data and interaction logs are collected. "
                "For example: SEM and FM overview images, Z-stacks, and feature placement and status. "
                "By default, only a 10% random sample of relevant events is included; "
                "enabling it for the session collects all of them. "
                "Logs may incidentally contain a user-defined file path, but personal identifiers "
                "(e.g. usernames) are stripped from such paths before transmission. Data is stored "
                "securely on EU servers and never shared with third parties.",
                data_collector.get_consent_default(),
                data_collector.get_consent(),
                "Enabled for the session "
                "(100% of the data collected until closing the Odemis window)",
            )

        main_sizer = wx.BoxSizer(wx.VERTICAL)
        main_sizer.Add(sizer, proportion=1, flag=wx.EXPAND | wx.ALL, border=self.MARGIN)
        self.SetSizer(main_sizer)
        self.SetMinSize((self.WIDTH, -1))
        self.Fit()
        self.CentreOnParent()
        self.Bind(wx.EVT_CLOSE, self._on_close)

    def _add_section(self, sizer: wx.Sizer, title: str, description: str,
                     default: bool, current: bool, enable_label: str
                     ) -> List[Tuple[bool, wx.RadioButton]]:
        """
        Add a section with a title, a description, and two radio buttons: the default
        consent (set by the organization), and the opposite consent, for the session.
        :param sizer: the sizer where to add the widgets.
        :param title: the title of the section.
        :param description: the explanation of the data shared.
        :param default: the consent set by the organization.
        :param current: the consent currently applied, which is selected.
        :param enable_label: the label of the radio button to enable for the session.
        :returns: (consent value, radio button) for each of the two choices.
        """
        title_txt = wx.StaticText(self, label=title)
        title_txt.SetFont(title_txt.GetFont().Bold())
        sizer.Add(title_txt, flag=wx.BOTTOM, border=10)

        desc = wx.StaticText(self, label=description)
        desc.Wrap(self.WIDTH - 2 * self.MARGIN)
        sizer.Add(desc, flag=wx.BOTTOM, border=10)

        # (consent value, label) of the two choices: the default one, and the opposite one
        if default:
            choices = [(True, "Enabled (default set by the organization)"),
                       (False, "Disabled for the session (until closing the Odemis window)")]
        else:
            choices = [(False, "Disabled (default set by the organization)"),
                       (True, enable_label)]

        radios = []
        for i, (value, label) in enumerate(choices):
            # The first radio button starts the group: exactly one is always selected
            style = wx.RB_GROUP if i == 0 else 0
            rb = wx.RadioButton(self, label=label, style=style)
            rb.SetValue(value == current)
            sizer.Add(rb, flag=wx.BOTTOM, border=10)
            radios.append((value, rb))
        return radios

    @staticmethod
    def _get_radio_value(radios: List[Tuple[bool, wx.RadioButton]], fallback: bool) -> bool:
        """
        :param radios: (consent value, radio button) of the choices.
        :param fallback: value returned if no radio button is selected.
        :returns: the consent value of the selected radio button.
        """
        for value, rb in radios:
            if rb.GetValue():
                return value
        return fallback

    def get_selection(self) -> bool:
        """
        :returns: the acquisition analytics consent value of the selected radio button.
        """
        return self._get_radio_value(self._radios, self._data_collector.get_consent())

    def get_telemetry_selection(self) -> bool:
        """
        :returns: the telemetry consent value of the selected radio button.
        """
        return self._get_radio_value(self._telemetry_radios, telemetry.get_consent())

    def _on_close(self, evt: wx.CloseEvent) -> None:
        """Save the selection when the window is closed."""
        tel_selection = self.get_telemetry_selection()
        # Only change it if needed, to avoid recording a spurious "telemetry_state" event
        if tel_selection != telemetry.get_consent():
            telemetry.set_session_consent(tel_selection)

        if self._show_analytics:
            self._data_collector.set_temporary_consent(self.get_selection())
        evt.Skip()  # default handling: close the window
