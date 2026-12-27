package com.example.personalaihomelab

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp

private val Background = Color(0xFF08090D)
private val Panel = Color(0xFF11151D)
private val Border = Color(0xFF29303B)
private val Accent = Color(0xFFFF646C)
private val Muted = Color(0xFFAEB7C3)

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val version = packageManager.getPackageInfo(packageName, 0).versionName ?: "Unknown"
        setContent { HomelabApp(version) }
    }
}

@Composable
private fun HomelabApp(version: String) {
    var screen by rememberSaveable { mutableStateOf("Home") }
    BackHandler(enabled = screen != "Home") { screen = "Home" }
    MaterialTheme(
        colorScheme = darkColorScheme(
            primary = Accent,
            background = Background,
            surface = Panel,
            onSurface = Color(0xFFF2F4F7),
        ),
    ) {
        Scaffold(
            containerColor = Background,
            bottomBar = {
                NavigationBar(containerColor = Panel) {
                    listOf("Home", "Settings").forEach { destination ->
                        NavigationBarItem(
                            selected = screen == destination,
                            onClick = { screen = destination },
                            icon = { Text(if (destination == "Home") "01" else "02") },
                            label = { Text(destination) },
                        )
                    }
                }
            },
        ) { padding ->
            BoxWithConstraints(
                modifier = Modifier.fillMaxSize().padding(padding),
            ) {
                val wide = maxWidth >= 600.dp
                Column(
                    modifier = Modifier.fillMaxSize().verticalScroll(rememberScrollState())
                        .padding(horizontal = if (wide) 32.dp else 20.dp, vertical = 24.dp),
                    verticalArrangement = Arrangement.spacedBy(16.dp),
                ) {
                    BrandHeader()
                    if (screen == "Home") {
                        HomeScreen(wide)
                    } else {
                        SettingsScreen(version)
                    }
                }
            }
        }
    }
}

@Composable
private fun BrandHeader() {
    Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
        Box(Modifier.width(4.dp).height(42.dp).background(Accent))
        Column {
            Text("PERSONAL AI", color = Accent, style = MaterialTheme.typography.labelMedium)
            Text("Homelab", style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.Bold)
        }
    }
}

@Composable
private fun HomeScreen(wide: Boolean) {
    Spacer(Modifier.height(8.dp))
    Text("Welcome home", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold)
    Text("Your homelab companion", color = Muted, style = MaterialTheme.typography.bodyLarge)
    PanelCard {
        Text("SYSTEM STATUS", color = Accent, style = MaterialTheme.typography.labelMedium)
        Spacer(Modifier.height(12.dp))
        StatusLine("PC")
        Spacer(Modifier.height(10.dp))
        StatusLine("Ollama")
        Spacer(Modifier.height(12.dp))
        Text(
            "Placeholder only. No connection has been attempted.",
            color = Muted,
            style = MaterialTheme.typography.bodySmall,
        )
    }
    Text("Explore", style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.SemiBold)
    val features = listOf(
        "AI Assistant" to "Conversations and insights",
        "Video Studio" to "Creative workflows",
        "Food" to "Meals and nutrition",
        "System" to "Your homelab at a glance",
    )
    features.chunked(if (wide) 2 else 1).forEach { row ->
        Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            row.forEach { (title, description) ->
                PanelCard(modifier = Modifier.weight(1f)) {
                    Text(title, style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
                    Spacer(Modifier.height(4.dp))
                    Text(description, color = Muted, style = MaterialTheme.typography.bodyMedium)
                    Spacer(Modifier.height(12.dp))
                    Text("Coming later", color = Accent, style = MaterialTheme.typography.labelMedium)
                }
            }
            if (wide && row.size == 1) Spacer(Modifier.weight(1f))
        }
    }
}

@Composable
private fun StatusLine(name: String) {
    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
        Text(name, fontWeight = FontWeight.Medium)
        Text("Not connected", color = Muted)
    }
}

@Composable
private fun SettingsScreen(version: String) {
    Spacer(Modifier.height(8.dp))
    Text("Settings", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold)
    PanelCard {
        Text("Application", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
        Spacer(Modifier.height(8.dp))
        Text("Personal AI Homelab · $version", color = Muted)
    }
    PanelCard {
        Text("Backend connection", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
        Spacer(Modifier.height(8.dp))
        Text("Not configured. Connection settings will be available later.", color = Muted)
    }
    PanelCard {
        Text("Appearance", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
        Spacer(Modifier.height(8.dp))
        Text("Dark theme with red accents", color = Muted)
    }
    PanelCard {
        Text("About", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
        Spacer(Modifier.height(8.dp))
        Text("A local-first homelab companion. Features and status are placeholders.", color = Muted)
    }
}

@Composable
private fun PanelCard(modifier: Modifier = Modifier, content: @Composable () -> Unit) {
    val shape = RoundedCornerShape(14.dp)
    Column(
        modifier = modifier.fillMaxWidth()
            .border(1.dp, Border, shape)
            .background(Brush.linearGradient(listOf(Panel, Color(0xFF17131A))), shape)
            .padding(18.dp),
        content = { content() },
    )
}
