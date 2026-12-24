using System.Text.Json.Nodes;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;

namespace SonatinaDashboard.Pages;

/// <summary>The AirPods as on an iPhone (1.4.0). Shows what the AirPods report: a control
/// they sent no value for is not on this model, and is hidden.</summary>
public sealed partial class AirPodsPage : Page, IStatusView
{
    private bool _updating;
    private readonly Dictionary<string, ToggleButton> _modes = [];
    private readonly Dictionary<string, ToggleButton> _cycle = [];
    private readonly Dictionary<Slider, DateTime> _touched = [];
    private readonly Dictionary<Slider, DispatcherQueueTimer> _timers = [];

    public AirPodsPage()
    {
        InitializeComponent();
        foreach (var (key, label, glyph) in Status.AirPodsModes)
        {
            var content = new StackPanel { Spacing = 6 };
            content.Children.Add(new FontIcon { Glyph = glyph, FontSize = 22 });
            content.Children.Add(new TextBlock { Text = label, HorizontalAlignment = HorizontalAlignment.Center });
            var button = new ToggleButton
            {
                Content = content,
                MinHeight = 76,
                HorizontalAlignment = HorizontalAlignment.Stretch,
            };
            button.Click += async (_, _) =>
            {
                foreach (var (other, b) in _modes)
                    b.IsChecked = other == key;
                await Send("mode", key);
            };
            Grid.SetColumn(button, _modes.Count);
            ModeRow.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            ModeRow.Children.Add(button);
            _modes[key] = button;

            var chip = new ToggleButton { Content = label, CornerRadius = new CornerRadius(16), Padding = new Thickness(14, 5, 14, 6) };
            chip.Click += async (_, _) => await SendCycle(chip);
            CycleRow.Children.Add(chip);
            _cycle[key] = chip;
        }
        Spatial.SetOptions([("off", L.T("Spento", "Off")), ("fixed", L.T("Fisso", "Fixed")),
                            ("head", L.T("Segue la testa", "Follows the head"))]);
        Spatial.Picked += mode => _ = Send("spatial", mode);
        SpatialCardPill.Set(L.T("Sperimentale", "Experimental"), "caution");
        HiresCardPill.Set(L.T("Sperimentale", "Experimental"), "caution");
        foreach (var slider in new[] { Adaptive, Tone, Room })
            _touched[slider] = DateTime.MinValue;
    }

    public void Update(JsonObject s)
    {
        _updating = true;
        try
        {
            var pods = J.At(s, "host", "airpods");
            var headset = Status.AirPodsHeadset(s);
            string status = J.S(pods, "status") ?? "";
            bool ready = status == "ready";
            bool enabled = Status.Host(s) is not null;

            PageName.Text = J.S(headset, "name") ?? "AirPods";
            string model = J.S(pods, "info", "model_name") ?? J.S(headset, "airpods", "model_name") ?? "AirPods";
            bool connected = J.B(headset, "connected");
            SubTitle.Text = model + " · " + (connected ? L.T("collegate", "connected") + " · " + Status.CodecLine(s)
                                                       : L.T("non collegate", "not connected"));
            MasterSwitch.IsOn = J.B(s, "host", "options", "airpods_controls");
            MasterSwitch.IsEnabled = enabled;
            Live.Visibility = ready ? Visibility.Visible : Visibility.Collapsed;
            StateBar.IsOpen = !ready;
            if (!ready)
            {
                StateBar.Severity = status == "failed" ? InfoBarSeverity.Warning : InfoBarSeverity.Informational;
                (StateBar.Title, StateBar.Message) = !connected
                    ? (L.T("AirPods non collegate", "AirPods not connected"),
                       L.T("Indossale o apri la custodia: i comandi compaiono quando sono collegate.",
                           "Put them on or open the case: the controls appear once they are connected."))
                    : !MasterSwitch.IsOn
                    ? (L.T("Comandi spenti", "Controls off"), L.T("Accendili qui sotto.", "Turn them on below."))
                    : status == "failed"
                    ? (L.T("Le AirPods non rispondono ai comandi", "The AirPods do not answer the controls"),
                       L.T("La musica funziona. Per riprovare rimettile nella custodia e tirale fuori.",
                           "The music works. To try again put them in the case and take them out."))
                    : (L.T("Collegamento dei comandi…", "Connecting the controls…"), "");
                return;
            }

            Battery(pods, "left", LeftBox, LeftRing, LeftLevel, LeftState);
            Battery(pods, "right", RightBox, RightRing, RightLevel, RightState);
            Battery(pods, "case", CaseBox, CaseRing, CaseLevel, CaseState);

            // listening mode
            string mode = J.S(pods, "mode") ?? "";
            var offered = J.Strings(pods, "modes").ToHashSet();
            int column = 0;
            foreach (var (key, button) in _modes)
            {
                button.IsChecked = key == mode;
                bool shown = offered.Contains(key);
                button.Visibility = shown ? Visibility.Visible : Visibility.Collapsed;
                ModeRow.ColumnDefinitions[column++].Width = shown ? new GridLength(1, GridUnitType.Star) : new GridLength(0);
            }
            ModeHint.Text = mode switch
            {
                "off" => L.T("Né cancellazione né trasparenza.", "Neither cancellation nor transparency."),
                "anc" => L.T("Toglie i rumori intorno a te.", "Removes the noise around you."),
                "adaptive" => L.T("Mescola cancellazione e trasparenza secondo quello che hai intorno.",
                                  "Blends cancellation and transparency according to your surroundings."),
                "transparency" => L.T("Fa sentire quello che succede intorno.", "Lets you hear what is around you."),
                _ => L.T("Le AirPods stanno mandando le impostazioni…", "The AirPods are sending their settings…"),
            };
            AdaptivePanel.Visibility = mode == "adaptive" && J.I(pods, "adaptive_level") is not null
                ? Visibility.Visible : Visibility.Collapsed;
            Place(Adaptive, J.I(pods, "adaptive_level"));
            Switch(pods, Conversation, ConversationRow);
            Switch(pods, PersonalVolume, PersonalVolumeRow);
            Switch(pods, OneBud, OneBudRow);
            Switch(pods, AllowOff, AllowOffRow);

            // stem
            bool complete = J.B(pods, "complete");
            StemCard.Visibility = EarCard.Visibility = InfoCard.Visibility =
                complete ? Visibility.Visible : Visibility.Collapsed;
            Pick(StemLeft, J.S(pods, "stem", "left"));
            Pick(StemRight, J.S(pods, "stem", "right"));
            var cycle = J.Strings(pods, "cycle").ToHashSet();
            CyclePanel.Visibility = cycle.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
            foreach (var (key, chip) in _cycle)
            {
                chip.IsChecked = cycle.Contains(key);
                chip.Visibility = offered.Contains(key) || cycle.Contains(key) ? Visibility.Visible : Visibility.Collapsed;
            }
            Pick(PressSpeed, J.S(pods, "numbers", "press_speed"));
            Pick(HoldDuration, J.S(pods, "numbers", "hold_duration"));
            Switch(pods, VolumeSwipe, VolumeSwipeRow);

            // ears, microphone, sounds
            EarDetection.IsOn = J.B(s, "host", "options", "airpods_ear_pause");
            Duck.IsOn = J.B(s, "host", "options", "airpods_duck");
            DuckRow.Visibility = ConversationRow.Visibility;
            Switch(pods, Sleep, SleepRow);
            Pick(MicSide, J.S(pods, "mic_side"));
            Place(Tone, J.I(pods, "numbers", "tone_volume"));

            // spatial audio
            string spatial = J.S(s, "host", "spatial", "mode") ?? "off";
            Spatial.Set(spatial);
            Place(Room, J.I(s, "host", "spatial", "room"));
            SpatialPanel.Visibility = spatial == "off" ? Visibility.Collapsed : Visibility.Visible;
            HeadPanel.Visibility = spatial == "head" ? Visibility.Visible : Visibility.Collapsed;
            Invert.IsChecked = J.B(s, "host", "options", "airpods_spatial_invert");
            int yaw = J.I(pods, "yaw") ?? 0;
            SpatialState.Text = spatial switch
            {
                "head" when J.S(pods, "motion") == "none" =>
                    L.T("Le AirPods non mandano i movimenti della testa: il suono resta fisso.",
                        "The AirPods are not sending the head motion: the sound stays fixed."),
                "head" when !J.B(pods, "head") => L.T("In attesa dei movimenti della testa: per ora il suono resta fisso.",
                                                      "Waiting for the head motion: the sound stays fixed for now."),
                "head" => Math.Abs(yaw) < 5 ? L.T("Testa al centro", "Head at the centre")
                    : yaw > 0 ? L.T($"Testa girata di {yaw}° a sinistra", $"Head turned {yaw}° to the left")
                              : L.T($"Testa girata di {-yaw}° a destra", $"Head turned {-yaw}° to the right"),
                _ => "",
            };

            // microphone stream
            Hires.IsOn = J.B(s, "host", "options", "airpods_hires_mic");
            Hires.IsEnabled = J.B(pods, "can_stream_mic");
            HiresState.Text = Status.HdMic(s) ? L.T("In uso adesso", "In use now") : "";
            HiresState.Visibility = HiresState.Text.Length > 0 ? Visibility.Visible : Visibility.Collapsed;

            // name and information
            if (NameBox.FocusState == FocusState.Unfocused)
                NameBox.Text = J.S(pods, "info", "name") ?? PageName.Text;
            var lines = new List<string>();
            void Line(string it, string en, string key)
            {
                if (J.S(pods, "info", key) is string v)
                    lines.Add(L.T(it, en) + ": " + v);
            }
            Line("Modello", "Model", "model");
            Line("Firmware", "Firmware", "firmware");
            Line("Numero di serie", "Serial number", "serial");
            Line("AirPod sinistro", "Left AirPod", "left_serial");
            Line("AirPod destro", "Right AirPod", "right_serial");
            string info = string.Join("\n", lines);
            if (InfoText.Text != info)               // keeps a selection being copied
                InfoText.Text = info;
        }
        finally
        {
            _updating = false;
        }
    }

    // -- values -> controls -----------------------------------------------------
    private static void Battery(JsonNode? pods, string part, StackPanel box, ProgressRing ring, TextBlock level, TextBlock state)
    {
        var battery = J.At(pods, "battery", part);
        box.Visibility = battery is null ? Visibility.Collapsed : Visibility.Visible;
        if (battery is null)
            return;
        int percent = J.I(battery, "percent") ?? 0;
        bool charging = J.B(battery, "charging");
        ring.Value = percent;
        ring.Foreground = Ui.Res(charging ? "SystemFillColorSuccessBrush"
                                 : percent <= 15 ? "SystemFillColorCriticalBrush" : "AccentFillColorDefaultBrush");
        level.Text = $"{percent} %";
        var words = new List<string>();
        if (part != "case" && J.S(pods, "ear", part) is string ear)
            words.Add(ear switch
            {
                "in" => L.T("nell’orecchio", "in the ear"),
                "case" => L.T("nella custodia", "in the case"),
                _ => L.T("fuori dall’orecchio", "out of the ear"),
            });
        if (charging)
            words.Add(L.T("in carica", "charging"));
        if (J.B(battery, "away"))
            words.Add(L.T("ultimo valore", "last value"));
        state.Text = string.Join(" · ", words);
    }

    private static void Switch(JsonNode? pods, ToggleSwitch toggle, FrameworkElement row)
    {
        string name = (string)toggle.Tag;
        bool known = J.At(pods, "switches", name) is not null;
        row.Visibility = known ? Visibility.Visible : Visibility.Collapsed;
        if (known)
            toggle.IsOn = J.B(pods, "switches", name);
    }

    private static void Pick(ComboBox box, string? value)
    {
        box.Visibility = value is null ? Visibility.Collapsed : Visibility.Visible;
        foreach (var item in box.Items.OfType<ComboBoxItem>())
            if ((string)item.Tag == value && !ReferenceEquals(box.SelectedItem, item))
                box.SelectedItem = item;
    }

    /// <summary>A slider follows the status, but not while it is being moved.</summary>
    private void Place(Slider slider, int? value)
    {
        slider.Visibility = value is null ? Visibility.Collapsed : Visibility.Visible;
        if (value is int v && DateTime.UtcNow - _touched[slider] > TimeSpan.FromSeconds(1.5))
            slider.Value = v;
    }

    // -- controls -> AirPods ------------------------------------------------------
    private static async Task Send(string name, JsonNode? value) =>
        await Ui.Run("airpods_set", new JsonObject { ["name"] = name, ["value"] = value });

    private async void Switch_Toggled(object sender, RoutedEventArgs e)
    {
        if (!_updating && sender is ToggleSwitch toggle)
            await Send((string)toggle.Tag, toggle.IsOn);
    }

    private async void Option_Toggled(object sender, RoutedEventArgs e)
    {
        if (!_updating && sender is ToggleSwitch toggle)
            await Ui.Run("set_option", new JsonObject { ["name"] = (string)toggle.Tag, ["value"] = toggle.IsOn });
    }

    private async void Choice_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_updating || sender is not ComboBox { SelectedItem: ComboBoxItem item } box)
            return;
        string value = (string)item.Tag;
        await Send((string)box.Tag, int.TryParse(value, out int number) ? number : value);
    }

    private async Task SendCycle(ToggleButton changed)
    {
        var chosen = _cycle.Where(c => c.Value.IsChecked == true).Select(c => c.Key).ToList();
        if (chosen.Count < 2)
        {
            changed.IsChecked = true;
            App.Shell?.ShowMessage(L.T("Servono almeno due modalità.", "At least two modes are needed."));
            return;
        }
        await Send("cycle", new JsonArray(chosen.Select(k => (JsonNode?)JsonValue.Create(k)).ToArray()));
    }

    private void Slider_Changed(object sender, RangeBaseValueChangedEventArgs e)
    {
        if (_updating || sender is not Slider slider || !_touched.ContainsKey(slider))
            return;
        _touched[slider] = DateTime.UtcNow;
        if (!_timers.TryGetValue(slider, out var timer))
        {
            timer = DispatcherQueue.CreateTimer();
            timer.Interval = TimeSpan.FromMilliseconds(150);
            timer.IsRepeating = false;
            timer.Tick += async (_, _) => await Send((string)slider.Tag, (int)slider.Value);
            _timers[slider] = timer;
        }
        timer.Stop();
        timer.Start();
    }

    private async void Recenter_Click(object sender, RoutedEventArgs e) => await Send("recenter", null);

    private async void Invert_Click(object sender, RoutedEventArgs e) =>
        await Ui.Run("set_option", new JsonObject { ["name"] = "airpods_spatial_invert", ["value"] = Invert.IsChecked == true });

    private async void Rename_Click(object sender, RoutedEventArgs e)
    {
        string name = NameBox.Text.Trim();
        if (name.Length == 0)
            return;
        var (ok, _) = await Ui.Run("airpods_set", new JsonObject { ["name"] = "name", ["value"] = name });
        if (ok)
            App.Shell?.ShowMessage(L.T($"Ora si chiamano «{name}».", $"They are now called “{name}”."));
    }
}
