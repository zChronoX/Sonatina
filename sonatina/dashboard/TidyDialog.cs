using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace SonatinaDashboard;

/// <summary>1.3.1: shows exactly what tidying the audio devices will do, then runs it
/// (Windows asks for administrator permission once).</summary>
public static class TidyDialog
{
    public static List<string> Labels(JsonObject? s) =>
        J.A(s, "host", "tidy", "actions").Select(a => L.T(J.S(a, "it") ?? "", J.S(a, "en") ?? "")).ToList();

    public static async Task ShowAsync(XamlRoot root, JsonObject? s)
    {
        var labels = Labels(s);
        if (labels.Count == 0)
            return;
        var list = new StackPanel { Spacing = 6 };
        list.Children.Add(new TextBlock
        {
            Text = L.T("Sonatina farà queste modifiche (solo ai cavi VB-Audio: monitor e altoparlanti non vengono toccati):",
                       "Sonatina will make these changes (VB-Audio cables only: monitor and speakers are not touched):"),
            TextWrapping = TextWrapping.WrapWholeWords,
        });
        foreach (var label in labels)
            list.Children.Add(new TextBlock { Text = "• " + label, TextWrapping = TextWrapping.WrapWholeWords });
        list.Children.Add(new TextBlock
        {
            Text = L.T("Windows chiederà il permesso di amministratore. I dispositivi nascosti si possono riattivare da Impostazioni audio → Altre impostazioni audio.",
                       "Windows will ask for administrator permission. Hidden devices can be enabled again from Sound settings → More sound settings."),
            TextWrapping = TextWrapping.WrapWholeWords,
            Style = (Style)Application.Current.Resources["Hint"],
        });
        var dialog = new ContentDialog
        {
            XamlRoot = root,
            Title = L.T("Riordinare le uscite audio?", "Tidy the audio devices?"),
            Content = new ScrollViewer { Content = list, MaxHeight = 420 },
            PrimaryButtonText = L.T("Riordina", "Tidy"),
            CloseButtonText = L.T("Annulla", "Cancel"),
            DefaultButton = ContentDialogButton.Primary,
        };
        if (await dialog.ShowAsync() != ContentDialogResult.Primary)
            return;
        var (ok, result) = await Ui.Run("tidy_audio", null, 180000);
        if (ok)
            App.Shell?.ShowMessage(result?.GetValue<bool>() == true
                ? L.T("Uscite audio riordinate.", "Audio devices tidied.")
                : L.T("Non fatto (permesso negato o qualcosa non è riuscito): i dettagli sono nel log.",
                      "Not done (permission refused or something failed): details in the log."));
    }
}
