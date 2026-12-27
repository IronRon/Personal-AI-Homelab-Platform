package com.ronak.homelab.wear.presentation

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.wear.compose.foundation.lazy.TransformingLazyColumn
import androidx.wear.compose.foundation.lazy.rememberTransformingLazyColumnState
import androidx.wear.compose.material3.AppScaffold
import androidx.wear.compose.material3.Button
import androidx.wear.compose.material3.ListHeader
import androidx.wear.compose.material3.MaterialTheme
import androidx.wear.compose.material3.ScreenScaffold
import androidx.wear.compose.material3.SurfaceTransformation
import androidx.wear.compose.material3.Text
import androidx.wear.compose.material3.lazy.rememberTransformationSpec
import androidx.wear.compose.material3.lazy.transformedHeight
import com.ronak.homelab.wear.presentation.theme.PersonalAIHomelabTheme

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val version = packageManager.getPackageInfo(packageName, 0).versionName ?: "Unknown"
        setContent { WearApp(version) }
    }
}

@Composable
private fun WearApp(version: String) {
    var showAbout by rememberSaveable { mutableStateOf(false) }
    var refreshed by rememberSaveable { mutableStateOf(false) }
    BackHandler(enabled = showAbout) { showAbout = false }
    PersonalAIHomelabTheme {
        AppScaffold {
            key(showAbout) {
                val listState = rememberTransformingLazyColumnState()
                val transformation = rememberTransformationSpec()
                ScreenScaffold(scrollState = listState) { padding ->
                    TransformingLazyColumn(contentPadding = padding, state = listState) {
                        item {
                            ListHeader(
                                modifier = Modifier.fillMaxWidth().transformedHeight(this, transformation),
                                transformation = SurfaceTransformation(transformation),
                            ) {
                                Text(
                                    if (showAbout) "About" else "HOMELAB",
                                    color = MaterialTheme.colorScheme.primary,
                                )
                            }
                        }
                        if (showAbout) {
                            item {
                                ListHeader(
                                    modifier = Modifier.fillMaxWidth().transformedHeight(this, transformation),
                                    transformation = SurfaceTransformation(transformation),
                                ) { Text("Homelab Watch\nVersion $version") }
                            }
                            item {
                                ListHeader(
                                    modifier = Modifier.fillMaxWidth().transformedHeight(this, transformation),
                                    transformation = SurfaceTransformation(transformation),
                                ) { Text("Connection not configured. Placeholder only.") }
                            }
                            item {
                                Button(
                                    onClick = { showAbout = false },
                                    modifier = Modifier.fillMaxWidth().transformedHeight(this, transformation),
                                    transformation = SurfaceTransformation(transformation),
                                ) { Text("Back") }
                            }
                        } else {
                            item {
                                ListHeader(
                                    modifier = Modifier.fillMaxWidth().transformedHeight(this, transformation),
                                    transformation = SurfaceTransformation(transformation),
                                ) { Text("PC: Not connected\nOllama: Not connected") }
                            }
                            item {
                                ListHeader(
                                    modifier = Modifier.fillMaxWidth().transformedHeight(this, transformation),
                                    transformation = SurfaceTransformation(transformation),
                                ) {
                                    Text(
                                        if (refreshed) "Placeholder reset. No connection attempted."
                                        else "Placeholder status. No connection attempted.",
                                    )
                                }
                            }
                            item {
                                Button(
                                    onClick = { refreshed = true },
                                    modifier = Modifier.fillMaxWidth().transformedHeight(this, transformation),
                                    transformation = SurfaceTransformation(transformation),
                                ) { Text("Refresh") }
                            }
                            item {
                                Button(
                                    onClick = { showAbout = true },
                                    modifier = Modifier.fillMaxWidth().transformedHeight(this, transformation),
                                    transformation = SurfaceTransformation(transformation),
                                ) { Text("About") }
                            }
                        }
                    }
                }
            }
        }
    }
}
