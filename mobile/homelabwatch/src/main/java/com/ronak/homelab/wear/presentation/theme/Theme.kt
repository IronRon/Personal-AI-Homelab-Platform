package com.ronak.homelab.wear.presentation.theme

import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import androidx.wear.compose.material3.MaterialTheme
import androidx.wear.compose.material3.ColorScheme

@Composable
fun PersonalAIHomelabTheme(
    content: @Composable () -> Unit
) {
    MaterialTheme(
        colorScheme = ColorScheme(
            primary = Color(0xFFFF646C),
            onPrimary = Color(0xFF340008),
            background = Color.Black,
            onBackground = Color(0xFFF2F4F7),
        ),
        content = content
    )
}