import streamlit as st
import re
import os
import tarfile
import tempfile
import requests
import subprocess
import shutil
import logging
from pathlib import Path
from typing import Optional, List, Tuple
import io
import base64

try:
    import pypandoc
except ImportError:
    pypandoc = None

try:
    import pymupdf4llm
except ImportError:
    pymupdf4llm = None

try:
    import fitz
except ImportError:
    fitz = None

st.set_page_config(
    page_title="arXiv 📄 Markdown",
    page_icon="📄",
    layout="wide",
    initial_sidebar_state="collapsed"
)

CUSTOM_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Baloo+2:wght@400;600;700;800&family=Space+Grotesk:wght@300;400;500;600;700&display=swap');

:root {
    --bg-dark: #0a0a0f;
    --bg-card: rgba(15, 15, 25, 0.85);
    --bg-card-hover: rgba(20, 20, 35, 0.9);
    --text-primary: rgba(255, 255, 255, 0.95);
    --text-secondary: rgba(255, 255, 255, 0.55);
    --accent-pink: #ff2d7a;
    --accent-purple: #7c3aed;
    --accent-cyan: #00d4ff;
    --accent-yellow: #ffd600;
    --shadow-soft: 0 20px 60px rgba(0, 0, 0, 0.4), 0 8px 24px rgba(0, 0, 0, 0.3);
    --shadow-hard: 0 30px 80px rgba(124, 58, 237, 0.35), 0 12px 32px rgba(255, 45, 122, 0.2);
    --shadow-glow: 0 0 40px rgba(124, 58, 237, 0.5), 0 0 80px rgba(255, 45, 122, 0.3);
}

* {
    margin: 0;
    padding: 0;
    box-sizing: border-box;
}

html, body, [data-testid="stAppViewContainer"] {
    background: var(--bg-dark);
    min-height: 100vh;
    font-family: 'Space Grotesk', sans-serif;
}

/* Subtle grain overlay - reduced opacity */
.grain-overlay {
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    pointer-events: none;
    z-index: 9999;
    opacity: 0.015;
    background-image: url("data:image/svg+xml,%3Csvg viewBox='0 0 256 256' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='noise'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.85' numOctaves='4' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23noise)'/%3E%3C/svg%3E");
    animation: grainShift 8s steps(10) infinite;
}

@keyframes grainShift {
    0%, 100% { transform: translate(0, 0); }
    10% { transform: translate(-5%, 3%); }
    20% { transform: translate(4%, -2%); }
    30% { transform: translate(-3%, -4%); }
    40% { transform: translate(2%, 5%); }
    50% { transform: translate(-4%, 1%); }
    60% { transform: translate(3%, -3%); }
    70% { transform: translate(-2%, 4%); }
    80% { transform: translate(5%, -1%); }
    90% { transform: translate(-1%, -5%); }
}

/* Ambient gradient orbs - subtle background depth */
.ambient-orbs {
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    pointer-events: none;
    z-index: 0;
    overflow: hidden;
}

.ambient-orb {
    position: absolute;
    border-radius: 50%;
    filter: blur(120px);
    opacity: 0.15;
    animation: orbFloat 30s ease-in-out infinite;
}

@keyframes orbFloat {
    0%, 100% { transform: translate3d(0, 0, 0) scale(1); }
    33% { transform: translate3d(80px, -60px, 0) scale(1.1); }
    66% { transform: translate3d(-40px, 80px, 0) scale(0.9); }
}

/* Main Container */
.main-container {
    position: relative;
    z-index: 10;
    max-width: 900px;
    margin: 0 auto;
    padding: 60px 24px 100px;
}

/* Header with 3D Effect */
.header {
    text-align: center;
    margin-bottom: 60px;
    animation: headerReveal 1s cubic-bezier(0.34, 1.56, 0.64, 1) forwards;
    opacity: 0;
    transform: translateY(30px);
}

@keyframes headerReveal {
    to { opacity: 1; transform: translateY(0); }
}

.header-title {
    font-family: 'Baloo 2', cursive;
    font-weight: 800;
    font-size: clamp(2.5rem, 6vw, 4.5rem);
    line-height: 1.1;
    letter-spacing: -0.02em;
    background: linear-gradient(135deg, 
        #fff 0%, 
        #f0f0ff 25%, 
        #e8d5ff 50%, 
        #ffd5f0 75%, 
        #fff 100%
    );
    background-size: 200% 200%;
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
    background-clip: text;
    text-fill-color: transparent;
    filter: drop-shadow(0 4px 20px rgba(124, 58, 237, 0.4))
            drop-shadow(0 8px 40px rgba(255, 45, 122, 0.25))
            drop-shadow(0 0 60px rgba(0, 212, 255, 0.15));
    animation: titleShimmer 4s ease-in-out infinite;
}

@keyframes titleShimmer {
    0%, 100% { background-position: 0% 50%; filter: drop-shadow(0 4px 20px rgba(124, 58, 237, 0.4)) drop-shadow(0 8px 40px rgba(255, 45, 122, 0.25)) drop-shadow(0 0 60px rgba(0, 212, 255, 0.15)); }
    50% { background-position: 100% 50%; filter: drop-shadow(0 4px 20px rgba(255, 45, 122, 0.4)) drop-shadow(0 8px 40px rgba(0, 212, 255, 0.25)) drop-shadow(0 0 60px rgba(124, 58, 237, 0.15)); }
}

.header-subtitle {
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 400;
    font-size: clamp(1rem, 2vw, 1.25rem);
    color: rgba(255, 255, 255, 0.6);
    margin-top: 12px;
    letter-spacing: 0.05em;
    text-transform: uppercase;
}

/* Input Card - dark glassmorphism */
.input-card {
    background: rgba(15, 15, 25, 0.85);
    border-radius: 28px;
    padding: 40px 36px;
    box-shadow: 
        0 20px 60px rgba(0, 0, 0, 0.4),
        0 8px 24px rgba(0, 0, 0, 0.3),
        inset 0 1px 0 rgba(255, 255, 255, 0.05);
    backdrop-filter: blur(20px);
    -webkit-backdrop-filter: blur(20px);
    border: 1px solid rgba(124, 58, 237, 0.15);
    animation: cardReveal 0.8s cubic-bezier(0.34, 1.56, 0.64, 1) forwards;
    animation-delay: 0.2s;
    opacity: 0;
    transform: translateY(40px) scale(0.95);
    position: relative;
    overflow: hidden;
}

.input-card::before {
    content: '';
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    height: 2px;
    background: linear-gradient(90deg, var(--accent-pink), var(--accent-purple), var(--accent-cyan), var(--accent-yellow));
    background-size: 300% 100%;
    animation: borderFlow 3s linear infinite;
}

.input-card::after {
    content: '';
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    bottom: 0;
    background: radial-gradient(ellipse at 50% 0%, rgba(124, 58, 237, 0.08) 0%, transparent 60%);
    pointer-events: none;
}

@keyframes borderFlow {
    0% { background-position: 0% 50%; }
    100% { background-position: 300% 50%; }
}

@keyframes cardReveal {
    to { opacity: 1; transform: translateY(0) scale(1); }
}

.input-wrapper {
    position: relative;
    margin-bottom: 24px;
}

.input-label {
    display: block;
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 500;
    font-size: 0.875rem;
    color: rgba(255, 255, 255, 0.55);
    margin-bottom: 10px;
    letter-spacing: 0.02em;
}

.stTextInput > div > div > input {
    font-family: 'Space Grotesk', sans-serif !important;
    font-size: 1.125rem !important;
    font-weight: 400 !important;
    color: rgba(255, 255, 255, 0.95) !important;
    background: rgba(10, 10, 20, 0.7) !important;
    border: 2px solid rgba(124, 58, 237, 0.2) !important;
    border-radius: 16px !important;
    padding: 18px 22px !important;
    box-shadow: 
        inset 0 2px 8px rgba(0, 0, 0, 0.3),
        0 0 0 1px rgba(124, 58, 237, 0.1) !important;
    transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1) !important;
}

.stTextInput > div > div > input:focus {
    border-color: var(--accent-purple) !important;
    box-shadow: 
        0 0 0 4px rgba(124, 58, 237, 0.2),
        0 8px 32px rgba(124, 58, 237, 0.15),
        inset 0 2px 8px rgba(0, 0, 0, 0.3) !important;
    outline: none !important;
    transform: translateY(-2px);
    background: rgba(15, 15, 30, 0.85) !important;
}

.stTextInput > div > div > input::placeholder {
    color: rgba(255, 255, 255, 0.35) !important;
    font-weight: 400 !important;
}

/* Convert Button */
.convert-btn {
    width: 100%;
    padding: 20px 32px !important;
    font-family: 'Baloo 2', cursive !important;
    font-weight: 700 !important;
    font-size: 1.25rem !important;
    color: #fff !important;
    background: linear-gradient(135deg, var(--accent-pink), var(--accent-purple)) !important;
    border: none !important;
    border-radius: 18px !important;
    cursor: pointer !important;
    box-shadow: 
        0 8px 32px rgba(255, 45, 122, 0.4),
        0 4px 16px rgba(124, 58, 237, 0.3),
        inset 0 1px 0 rgba(255, 255, 255, 0.2) !important;
    transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1) !important;
    position: relative !important;
    overflow: hidden !important;
    animation: pulseGlow 3s ease-in-out infinite !important;
}

.convert-btn::before {
    content: '';
    position: absolute;
    top: 0;
    left: -100%;
    width: 100%;
    height: 100%;
    background: linear-gradient(90deg, transparent, rgba(255,255,255,0.3), transparent);
    animation: shimmer 2s ease-in-out infinite;
}

@keyframes shimmer {
    0% { left: -100%; }
    100% { left: 100%; }
}

@keyframes pulseGlow {
    0%, 100% { 
        box-shadow: 
            0 8px 32px rgba(255, 45, 122, 0.4),
            0 4px 16px rgba(124, 58, 237, 0.3),
            inset 0 1px 0 rgba(255, 255, 255, 0.2);
    }
    50% { 
        box-shadow: 
            0 12px 48px rgba(255, 45, 122, 0.55),
            0 6px 24px rgba(124, 58, 237, 0.45),
            inset 0 1px 0 rgba(255, 255, 255, 0.2),
            0 0 60px rgba(124, 58, 237, 0.3);
    }
}

.convert-btn:hover {
    transform: translateY(-4px) scale(1.02) !important;
    box-shadow: 
        0 16px 48px rgba(255, 45, 122, 0.5),
        0 8px 24px rgba(124, 58, 237, 0.4),
        inset 0 1px 0 rgba(255, 255, 255, 0.25),
        0 0 80px rgba(124, 58, 237, 0.4) !important;
}

.convert-btn:active {
    transform: translateY(-2px) scale(0.98) !important;
}

.convert-btn:disabled {
    opacity: 0.6;
    cursor: not-allowed !important;
    animation: none !important;
}

/* Processing Spinner */
.processing-container {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    padding: 60px 20px;
    animation: fadeIn 0.3s ease-out;
}

@keyframes fadeIn {
    from { opacity: 0; transform: translateY(10px); }
    to { opacity: 1; transform: translateY(0); }
}

.orbit-spinner {
    position: relative;
    width: 100px;
    height: 100px;
    margin-bottom: 24px;
}

.orbit-ring {
    position: absolute;
    border: 3px solid transparent;
    border-radius: 50%;
    border-top-color: var(--ring-color);
    border-right-color: var(--ring-color);
    animation: orbitSpin 2s linear infinite;
    filter: drop-shadow(0 0 12px var(--ring-color));
}

.orbit-ring:nth-child(1) { width: 100px; height: 100px; --ring-color: var(--accent-pink); animation-duration: 2s; }
.orbit-ring:nth-child(2) { width: 70px; height: 70px; top: 15px; left: 15px; --ring-color: var(--accent-purple); animation-duration: 1.5s; animation-direction: reverse; }
.orbit-ring:nth-child(3) { width: 40px; height: 40px; top: 30px; left: 30px; --ring-color: var(--accent-cyan); animation-duration: 1s; }

@keyframes orbitSpin {
    from { transform: rotate(0deg); }
    to { transform: rotate(360deg); }
}

.orbit-core {
    position: absolute;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -50%);
    width: 24px;
    height: 24px;
    border-radius: 50%;
    background: linear-gradient(135deg, var(--accent-pink), var(--accent-purple), var(--accent-cyan));
    background-size: 200% 200%;
    animation: corePulse 1.5s ease-in-out infinite, coreShimmer 3s linear infinite;
    box-shadow: 
        0 0 20px rgba(255, 45, 122, 0.6),
        0 0 40px rgba(124, 58, 237, 0.4),
        0 0 60px rgba(0, 212, 255, 0.3);
}

@keyframes corePulse {
    0%, 100% { transform: translate(-50%, -50%) scale(1); }
    50% { transform: translate(-50%, -50%) scale(1.2); }
}

@keyframes coreShimmer {
    0% { background-position: 0% 50%; }
    100% { background-position: 200% 50%; }
}

.processing-text {
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 500;
    font-size: 1.125rem;
    color: rgba(255, 255, 255, 0.85);
    text-align: center;
    max-width: 400px;
    line-height: 1.6;
}

.processing-text .step {
    color: var(--accent-cyan);
    font-weight: 600;
}

/* Output Cards */
.output-section {
    margin-top: 40px;
    animation: slideUp 0.6s cubic-bezier(0.34, 1.56, 0.64, 1) forwards;
    opacity: 0;
    transform: translateY(30px);
}

@keyframes slideUp {
    to { opacity: 1; transform: translateY(0); }
}

.status-badge {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 10px 20px;
    border-radius: 100px;
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 600;
    font-size: 0.875rem;
    margin-bottom: 24px;
    animation: badgePop 0.5s cubic-bezier(0.34, 1.56, 0.64, 1) forwards;
    animation-delay: 0.3s;
    opacity: 0;
    transform: scale(0.8);
}

@keyframes badgePop {
    to { opacity: 1; transform: scale(1); }
}

.status-badge.success {
    background: linear-gradient(135deg, rgba(76, 175, 80, 0.15), rgba(76, 175, 80, 0.05));
    color: #4caf50;
    border: 1px solid rgba(76, 175, 80, 0.3);
    box-shadow: 0 4px 20px rgba(76, 175, 80, 0.15);
}

.status-badge.warning {
    background: linear-gradient(135deg, rgba(255, 152, 0, 0.15), rgba(255, 152, 0, 0.05));
    color: #ff9800;
    border: 1px solid rgba(255, 152, 0, 0.3);
    box-shadow: 0 4px 20px rgba(255, 152, 0, 0.15);
}

/* Tabs */
.custom-tabs {
    display: flex;
    gap: 8px;
    background: rgba(255, 255, 255, 0.1);
    padding: 6px;
    border-radius: 16px;
    margin-bottom: 24px;
    backdrop-filter: blur(10px);
    border: 1px solid rgba(255, 255, 255, 0.15);
}

.custom-tab {
    flex: 1;
    padding: 14px 24px;
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 600;
    font-size: 0.9375rem;
    color: rgba(255, 255, 255, 0.6);
    background: transparent;
    border: none;
    border-radius: 12px;
    cursor: pointer;
    transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
    position: relative;
    overflow: hidden;
}

.custom-tab:hover {
    color: rgba(255, 255, 255, 0.9);
    background: rgba(255, 255, 255, 0.05);
}

.custom-tab.active {
    color: #fff;
    background: linear-gradient(135deg, var(--accent-pink), var(--accent-purple));
    box-shadow: 
        0 4px 20px rgba(255, 45, 122, 0.35),
        0 2px 8px rgba(124, 58, 237, 0.25),
        inset 0 1px 0 rgba(255, 255, 255, 0.2);
}

.tab-content {
    animation: tabFade 0.3s ease-out;
}

@keyframes tabFade {
    from { opacity: 0; transform: translateX(20px); }
    to { opacity: 1; transform: translateX(0); }
}

/* Preview Card - Dark paper texture */
.preview-card {
    background: rgba(20, 20, 30, 0.92);
    border-radius: 24px;
    padding: 48px;
    box-shadow: 
        0 20px 60px rgba(0, 0, 0, 0.4),
        0 8px 24px rgba(0, 0, 0, 0.3),
        inset 0 1px 0 rgba(255, 255, 255, 0.03);
    backdrop-filter: blur(20px);
    -webkit-backdrop-filter: blur(20px);
    border: 1px solid rgba(124, 58, 237, 0.1);
    position: relative;
    overflow: hidden;
}

.preview-card::before {
    content: '';
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    bottom: 0;
    background-image: url("data:image/svg+xml,%3Csvg viewBox='0 0 200 200' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='paper'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.03' numOctaves='5' stitchTiles='stitch'/%3E%3CfeColorMatrix type='saturate' values='0'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23paper)' opacity='0.03'/%3E%3C/svg%3E");
    pointer-events: none;
    z-index: 1;
}

.preview-content {
    position: relative;
    z-index: 2;
    font-family: 'Space Grotesk', sans-serif;
    font-size: 1rem;
    line-height: 1.8;
    color: rgba(255, 255, 255, 0.92);
}

.preview-content h1, .preview-content h2, .preview-content h3 {
    font-family: 'Baloo 2', cursive;
    font-weight: 700;
    color: rgba(255, 255, 255, 0.98);
    margin-top: 1.5em;
    margin-bottom: 0.5em;
}

.preview-content h1 { font-size: 2rem; border-bottom: 3px solid var(--accent-pink); padding-bottom: 0.25em; }
.preview-content h2 { font-size: 1.5rem; color: var(--accent-purple); }
.preview-content h3 { font-size: 1.25rem; }

.preview-content p { margin-bottom: 1em; }
.preview-content code {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    background: linear-gradient(135deg, rgba(124, 58, 237, 0.2), rgba(255, 45, 122, 0.2));
    padding: 0.2em 0.5em;
    border-radius: 6px;
    font-size: 0.9em;
    color: var(--accent-cyan);
}
.preview-content pre {
    background: rgba(5, 5, 15, 0.9);
    border-radius: 14px;
    padding: 20px;
    overflow-x: auto;
    margin: 1.5em 0;
    box-shadow: inset 0 2px 8px rgba(0,0,0,0.4);
    border: 1px solid rgba(124, 58, 237, 0.15);
}
.preview-content pre code {
    background: transparent;
    padding: 0;
    color: #e8e8f0;
    font-size: 0.875rem;
    line-height: 1.7;
}
.preview-content blockquote {
    border-left: 4px solid var(--accent-pink);
    padding-left: 20px;
    margin: 1.5em 0;
    color: rgba(255, 255, 255, 0.65);
    font-style: italic;
}
.preview-content table {
    width: 100%;
    border-collapse: collapse;
    margin: 1.5em 0;
}
.preview-content th, .preview-content td {
    padding: 12px 16px;
    text-align: left;
    border-bottom: 1px solid rgba(124, 58, 237, 0.15);
}
.preview-content th {
    font-weight: 600;
    color: var(--accent-purple);
    background: rgba(124, 58, 237, 0.1);
}
.preview-content img {
    max-width: 100%;
    border-radius: 12px;
    box-shadow: 0 20px 60px rgba(0, 0, 0, 0.4);
}
.preview-content hr {
    border: none;
    height: 2px;
    background: linear-gradient(90deg, transparent, var(--accent-pink), var(--accent-purple), transparent);
    margin: 2em 0;
    border-radius: 1px;
}
.preview-content .math-inline {
    background: linear-gradient(135deg, rgba(0, 212, 255, 0.15), rgba(124, 58, 237, 0.15));
    padding: 0.15em 0.4em;
    border-radius: 4px;
    font-family: 'JetBrains Mono', monospace;
    color: var(--accent-cyan);
}
.preview-content .math-block {
    background: linear-gradient(135deg, rgba(0, 212, 255, 0.08), rgba(124, 58, 237, 0.08));
    border-radius: 12px;
    padding: 16px 20px;
    margin: 1.5em 0;
    text-align: center;
    font-family: 'JetBrains Mono', monospace;
    color: var(--accent-cyan);
    overflow-x: auto;
    border: 1px solid rgba(0, 212, 255, 0.2);
}

/* Raw Code Card */
.raw-card {
    background: var(--bg-dark);
    border-radius: 24px;
    padding: 32px;
    box-shadow: var(--shadow-hard);
    border: 1px solid rgba(124, 58, 237, 0.2);
    position: relative;
    overflow: hidden;
}

.raw-card::before {
    content: '';
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    height: 2px;
    background: linear-gradient(90deg, var(--accent-pink), var(--accent-purple), var(--accent-cyan), var(--accent-yellow));
    background-size: 300% 100%;
    animation: borderFlow 3s linear infinite;
}

.raw-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 20px;
    padding-bottom: 16px;
    border-bottom: 1px solid rgba(124, 58, 237, 0.15);
}

.raw-title {
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 600;
    font-size: 1rem;
    color: rgba(255, 255, 255, 0.7);
    display: flex;
    align-items: center;
    gap: 10px;
}

.raw-title::before {
    content: '';
    width: 10px;
    height: 10px;
    border-radius: 50%;
    background: var(--accent-cyan);
    box-shadow: 0 0 12px var(--accent-cyan);
    animation: blink 2s ease-in-out infinite;
}

@keyframes blink {
    0%, 100% { opacity: 1; }
    50% { opacity: 0.4; }
}

.download-btn {
    padding: 12px 24px;
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 600;
    font-size: 0.875rem;
    color: #fff;
    background: linear-gradient(135deg, var(--accent-cyan), var(--accent-purple));
    border: none;
    border-radius: 12px;
    cursor: pointer;
    transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
    box-shadow: 0 4px 20px rgba(0, 212, 255, 0.35);
}

.download-btn:hover {
    transform: translateY(-2px);
    box-shadow: 0 8px 32px rgba(0, 212, 255, 0.5), 0 0 40px rgba(124, 58, 237, 0.3);
}

.raw-code {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 0.85rem;
    line-height: 1.7;
    color: #e8e8f0;
    background: transparent;
    border: none;
    outline: none;
    resize: none;
    width: 100%;
    min-height: 400px;
    max-height: 60vh;
    overflow: auto;
}

/* Syntax highlighting for raw code */
.raw-code .token.comment { color: #6a6a8a; font-style: italic; }
.raw-code .token.keyword { color: #ff6b9d; }
.raw-code .token.string { color: #7cff7c; }
.raw-code .token.function { color: #00d4ff; }
.raw-code .token.number { color: #ffd600; }
.raw-code .token.operator { color: #ff6b9d; }
.raw-code .token.punctuation { color: #aaaacc; }
.raw-code .token.tag { color: #ff6b9d; }
.raw-code .token.attr-name { color: #00d4ff; }
.raw-code .token.attr-value { color: #7cff7c; }
.raw-code .token.math { color: #00d4ff; background: rgba(0, 212, 255, 0.1); padding: 0 4px; border-radius: 3px; }

/* Logs */
.logs-container {
    margin-top: 40px;
    animation: slideUp 0.6s cubic-bezier(0.34, 1.56, 0.64, 1) forwards;
    animation-delay: 0.4s;
    opacity: 0;
    transform: translateY(30px);
}

.logs-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 16px;
    padding: 0 4px;
}

.logs-title {
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 600;
    font-size: 1rem;
    color: rgba(255, 255, 255, 0.7);
}

.logs-content {
    background: rgba(10, 10, 15, 0.9);
    border-radius: 16px;
    padding: 20px;
    max-height: 300px;
    overflow: auto;
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.8rem;
    line-height: 1.8;
    color: #a0a0b8;
    border: 1px solid rgba(124, 58, 237, 0.15);
}

.log-entry { padding: 4px 0; border-bottom: 1px solid rgba(255,255,255,0.02); }
.log-entry:last-child { border-bottom: none; }
.log-entry.info { color: #00d4ff; }
.log-entry.success { color: #7cff7c; }
.log-entry.warning { color: #ffd600; }
.log-entry.error { color: #ff6b9d; }
.log-entry .timestamp { color: #5a5a7a; margin-right: 12px; }

/* Hide default Streamlit elements */
#MainMenu { visibility: hidden; }
footer { visibility: hidden; }
header { visibility: hidden; }
.stDeployButton { display: none !important; }
[data-testid="stToolbar"] { display: none !important; }

/* Scrollbar styling */
::-webkit-scrollbar { width: 8px; height: 8px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: linear-gradient(135deg, var(--accent-pink), var(--accent-purple)); border-radius: 4px; }
::-webkit-scrollbar-thumb:hover { background: linear-gradient(135deg, var(--accent-purple), var(--accent-cyan)); }

/* Reduced motion */
@media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
        animation-duration: 0.01ms !important;
        animation-iteration-count: 1 !important;
        transition-duration: 0.01ms !important;
    }
}

/* Mobile responsive */
@media (max-width: 640px) {
    .main-container { padding: 40px 16px 80px; }
    .input-card { padding: 32px 24px; border-radius: 24px; }
    .preview-card { padding: 32px 24px; border-radius: 20px; }
    .raw-card { padding: 24px 20px; border-radius: 20px; }
    .custom-tab { padding: 12px 16px; font-size: 0.875rem; }
}
</style>
"""

ARXIV_ID_PATTERN = re.compile(
    r'(?:arxiv\.org/(?:abs|pdf)/)?(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+/\d{7}(?:v\d+)?)',
    re.IGNORECASE
)

TEX_MAIN_CANDIDATES = ['main.tex', 'ms.tex', 'paper.tex', 'article.tex', 'root.tex', 'text.tex']

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class ProcessLogger:
    def __init__(self):
        self.entries: List[Tuple[str, str]] = []

    def log(self, message: str, level: str = "info"):
        import time
        timestamp = time.strftime("%H:%M:%S")
        self.entries.append((level, message, timestamp))
        if level == "error":
            logger.error(message)
        elif level == "warning":
            logger.warning(message)
        else:
            logger.info(message)

    def get_logs_html(self) -> str:
        html = ""
        for level, msg, ts in self.entries:
            html += f'<div class="log-entry {level}"><span class="timestamp">[{ts}]</span>{msg}</div>'
        return html


def extract_arxiv_id(input_str: str) -> Optional[str]:
    input_str = input_str.strip()
    match = ARXIV_ID_PATTERN.search(input_str)
    if match:
        return match.group(1)
    if re.match(r'^(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+/\d{7}(?:v\d+)?)$', input_str):
        return input_str
    return None


def download_file(url: str, dest_path: str, logger: ProcessLogger, timeout: int = 60) -> bool:
    try:
        logger.log(f"Downloading: {url}")
        response = requests.get(url, stream=True, timeout=timeout)
        response.raise_for_status()
        with open(dest_path, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)
        logger.log(f"Saved to: {dest_path}", "success")
        return True
    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 404:
            logger.log(f"Not found (404): {url}", "warning")
        else:
            logger.log(f"HTTP error: {e}", "error")
        return False
    except Exception as e:
        logger.log(f"Download failed: {e}", "error")
        return False


def extract_archive(archive_path: str, extract_dir: str, logger: ProcessLogger) -> bool:
    try:
        logger.log(f"Extracting archive: {archive_path}")
        if archive_path.endswith('.tar.gz') or archive_path.endswith('.tgz'):
            with tarfile.open(archive_path, 'r:gz') as tar:
                tar.extractall(extract_dir)
        elif archive_path.endswith('.tar'):
            with tarfile.open(archive_path, 'r') as tar:
                tar.extractall(extract_dir)
        elif archive_path.endswith('.gz'):
            import gzip
            with gzip.open(archive_path, 'rb') as f_in:
                out_path = os.path.join(extract_dir, os.path.basename(archive_path)[:-3])
                with open(out_path, 'wb') as f_out:
                    shutil.copyfileobj(f_in, f_out)
        else:
            logger.log(f"Unknown archive format: {archive_path}", "error")
            return False
        logger.log(f"Extracted to: {extract_dir}", "success")
        return True
    except Exception as e:
        logger.log(f"Extraction failed: {e}", "error")
        return False


def find_main_tex_file(tex_dir: str, logger: ProcessLogger) -> Optional[str]:
    tex_files = []
    for root, dirs, files in os.walk(tex_dir):
        for f in files:
            if f.endswith('.tex'):
                full_path = os.path.join(root, f)
                rel_path = os.path.relpath(full_path, tex_dir)
                tex_files.append((rel_path, full_path))

    if not tex_files:
        logger.log("No .tex files found in source archive", "error")
        return None

    for candidate in TEX_MAIN_CANDIDATES:
        for rel, full in tex_files:
            if rel == candidate or rel.endswith('/' + candidate):
                logger.log(f"Found main TeX file (candidate): {rel}", "success")
                return full

    for rel, full in tex_files:
        try:
            with open(full, 'r', encoding='utf-8', errors='ignore') as f:
                content = f.read(5000)
                if r'\documentclass' in content:
                    logger.log(f"Found main TeX file (documentclass): {rel}", "success")
                    return full
        except Exception:
            continue

    largest = max(tex_files, key=lambda x: os.path.getsize(x[1]))
    logger.log(f"Using largest TeX file as main: {largest[0]}", "warning")
    return largest[1]


def resolve_inputs(main_tex_path: str, logger: ProcessLogger, visited: Optional[set] = None) -> str:
    if visited is None:
        visited = set()

    main_tex_path = os.path.abspath(main_tex_path)
    if main_tex_path in visited:
        return ""
    visited.add(main_tex_path)

    tex_dir = os.path.dirname(main_tex_path)

    try:
        with open(main_tex_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
    except Exception as e:
        logger.log(f"Failed to read {main_tex_path}: {e}", "error")
        return ""

    input_pattern = re.compile(r'\\(?:input|include)\{([^}]+)\}')

    def replace_input(match):
        included_file = match.group(1)
        if not included_file.endswith('.tex'):
            included_file += '.tex'

        included_path = os.path.join(tex_dir, included_file)
        if not os.path.exists(included_path):
            for root, dirs, files in os.walk(tex_dir):
                if included_file in files:
                    included_path = os.path.join(root, included_file)
                    break

        if os.path.exists(included_path):
            logger.log(f"Resolving \\input/{included_file}")
            return resolve_inputs(included_path, logger, visited)
        else:
            logger.log(f"Included file not found: {included_file}", "warning")
            return match.group(0)

    resolved = input_pattern.sub(replace_input, content)
    return resolved


def check_pandoc_available() -> bool:
    if pypandoc:
        try:
            pypandoc.get_pandoc_version()
            return True
        except Exception:
            pass
    try:
        subprocess.run(['pandoc', '--version'], capture_output=True, check=True)
        return True
    except Exception:
        return False


def convert_tex_to_markdown(tex_content: str, logger: ProcessLogger) -> Optional[str]:
    logger.log("Converting LaTeX to Markdown via Pandoc")
    try:
        if pypandoc:
            output = pypandoc.convert_text(
                tex_content,
                'markdown',
                format='latex',
                extra_args=[
                    '--wrap=none',
                    '--mathml',
                    '--strip-comments',
                    '-V', 'geometry:margin=1in'
                ]
            )
        else:
            with tempfile.NamedTemporaryFile(mode='w', suffix='.tex', delete=False, encoding='utf-8') as f:
                f.write(tex_content)
                tex_file = f.name
            try:
                result = subprocess.run(
                    ['pandoc', tex_file, '-f', 'latex', '-t', 'markdown',
                     '--wrap=none', '--mathml', '--strip-comments'],
                    capture_output=True, text=True, timeout=120
                )
                if result.returncode != 0:
                    logger.log(f"Pandoc error: {result.stderr}", "error")
                    return None
                output = result.stdout
            finally:
                os.unlink(tex_file)

        output = re.sub(r'\\\((.*?)\\\)', r'<span class="math-inline">$\1$</span>', output)
        output = re.sub(r'\\\[(.*?)\\\]', r'<div class="math-block">$$\1$$</div>', output, flags=re.DOTALL)
        output = re.sub(r'\\begin\{equation\*\?\}(.*?)\\end\{equation\*\?\}', r'<div class="math-block">$$\1$$</div>', output, flags=re.DOTALL)
        output = re.sub(r'\\begin\{align\*\?\}(.*?)\\end\{align\*\?\}', r'<div class="math-block">$$\1$$</div>', output, flags=re.DOTALL)
        output = re.sub(r'\\begin\{gather\*\?\}(.*?)\\end\{gather\*\?\}', r'<div class="math-block">$$\1$$</div>', output, flags=re.DOTALL)

        logger.log("LaTeX to Markdown conversion complete", "success")
        return output
    except Exception as e:
        logger.log(f"Pandoc conversion failed: {e}", "error")
        return None


def convert_pdf_to_markdown(arxiv_id: str, logger: ProcessLogger) -> Optional[str]:
    logger.log("Attempting PDF fallback conversion")
    pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"

    with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as f:
        pdf_path = f.name

    try:
        if not download_file(pdf_url, pdf_path, logger):
            return None

        if pymupdf4llm:
            logger.log("Converting PDF to Markdown using pymupdf4llm")
            try:
                md_text = pymupdf4llm.to_markdown(pdf_path)
                logger.log("PDF to Markdown conversion complete", "success")
                return md_text
            except Exception as e:
                logger.log(f"pymupdf4llm failed: {e}", "error")

        if fitz:
            logger.log("Converting PDF to Markdown using PyMuPDF (fitz)")
            try:
                doc = fitz.open(pdf_path)
                md_parts = []
                for page_num in range(len(doc)):
                    page = doc[page_num]
                    text = page.get_text("text")
                    if text.strip():
                        md_parts.append(f"## Page {page_num + 1}\n\n{text}")
                doc.close()
                logger.log("PDF to Markdown conversion complete", "success")
                return "\n\n".join(md_parts)
            except Exception as e:
                logger.log(f"PyMuPDF failed: {e}", "error")

        logger.log("No PDF conversion library available (need pymupdf4llm or PyMuPDF)", "error")
        return None
    finally:
        if os.path.exists(pdf_path):
            os.unlink(pdf_path)


def process_arxiv(arxiv_id: str, logger: ProcessLogger) -> Tuple[Optional[str], bool]:
    logger.log(f"Processing arXiv ID: {arxiv_id}")

    with tempfile.TemporaryDirectory() as tmpdir:
        src_url = f"https://arxiv.org/src/{arxiv_id}"
        archive_path = os.path.join(tmpdir, "source.tar.gz")

        if download_file(src_url, archive_path, logger):
            if extract_archive(archive_path, tmpdir, logger):
                main_tex = find_main_tex_file(tmpdir, logger)
                if main_tex:
                    logger.log("Resolving \\input and \\include commands")
                    full_tex = resolve_inputs(main_tex, logger)
                    if full_tex.strip():
                        markdown = convert_tex_to_markdown(full_tex, logger)
                        if markdown:
                            return markdown, True

    logger.log("TeX source unavailable or conversion failed, trying PDF fallback", "warning")
    markdown = convert_pdf_to_markdown(arxiv_id, logger)
    if markdown:
        return markdown, False

    return None, False


def create_download_link(markdown: str, filename: str) -> str:
    b64 = base64.b64encode(markdown.encode()).decode()
    return f'<a href="data:text/markdown;base64,{b64}" download="{filename}" class="download-btn">💾 Download .md</a>'


# Floating background shapes HTML
AMBIENT_BG = """
<div class="ambient-orbs">
    <div class="ambient-orb" style="--orb-color:#ff2d7a; width:400px; height:400px; top:-50px; left:-50px; animation-delay:0s;"></div>
    <div class="ambient-orb" style="--orb-color:#7c3aed; width:350px; height:350px; top:20%; right:-80px; animation-delay:-10s;"></div>
    <div class="ambient-orb" style="--orb-color:#00d4ff; width:300px; height:300px; bottom:10%; left:10%; animation-delay:-20s;"></div>
    <div class="ambient-orb" style="--orb-color:#ffd600; width:250px; height:250px; top:40%; right:15%; animation-delay:-5s;"></div>
</div>
<div class="grain-overlay"></div>
<style>
.ambient-orb {
    background: var(--orb-color);
}
</style>
"""


def main():
    st.markdown(CUSTOM_CSS, unsafe_allow_html=True)
    st.markdown(AMBIENT_BG, unsafe_allow_html=True)

    # Initialize session state
    if 'result_markdown' not in st.session_state:
        st.session_state.result_markdown = None
    if 'used_fallback' not in st.session_state:
        st.session_state.used_fallback = False
    if 'process_logger' not in st.session_state:
        st.session_state.process_logger = ProcessLogger()
    if 'arxiv_id' not in st.session_state:
        st.session_state.arxiv_id = ""
    if 'processing' not in st.session_state:
        st.session_state.processing = False
    if 'active_tab' not in st.session_state:
        st.session_state.active_tab = "preview"

    # Header
    st.markdown("""
    <div class="main-container">
        <div class="header">
            <h1 class="header-title">arXiv 📄 Markdown</h1>
            <p class="header-subtitle">Transform papers into beautiful markdown</p>
        </div>
    </div>
    """, unsafe_allow_html=True)

    # Main content container
    with st.container():
        st.markdown('<div class="main-container">', unsafe_allow_html=True)
        
        # Input Card
        st.markdown('<div class="input-card">', unsafe_allow_html=True)
        
        if not st.session_state.processing and st.session_state.result_markdown is None:
            # Input form
            with st.form(key="convert_form", clear_on_submit=False):
                st.markdown('<div class="input-wrapper">', unsafe_allow_html=True)
                st.markdown('<label class="input-label">arXiv ID or URL</label>', unsafe_allow_html=True)
                
                user_input = st.text_input(
                    "",
                    value=st.session_state.arxiv_id,
                    placeholder="Paste arXiv ID (e.g., 2301.12345) or URL here...",
                    label_visibility="collapsed",
                    key="arxiv_input"
                )
                st.markdown('</div>', unsafe_allow_html=True)
                
                col1, col2, col3 = st.columns([1, 2, 1])
                with col2:
                    submitted = st.form_submit_button(
                        "Convert!",
                        type="primary",
                        use_container_width=True
                    )
            
            if submitted and user_input:
                arxiv_id = extract_arxiv_id(user_input)
                if not arxiv_id:
                    st.error("Invalid arXiv ID or URL. Please check your input.")
                else:
                    st.session_state.arxiv_id = arxiv_id
                    st.session_state.process_logger = ProcessLogger()
                    st.session_state.processing = True
                    st.rerun()
        
        elif st.session_state.processing:
            # Processing spinner
            logger = st.session_state.process_logger
            latest_log = logger.entries[-1][1] if logger.entries else "Initializing..."
            
            st.markdown(f"""
            <div class="processing-container">
                <div class="orbit-spinner">
                    <div class="orbit-ring"></div>
                    <div class="orbit-ring"></div>
                    <div class="orbit-ring"></div>
                    <div class="orbit-core"></div>
                </div>
                <p class="processing-text">
                    <span class="step">{latest_log}</span>
                </p>
            </div>
            """, unsafe_allow_html=True)
            
            # Process in background
            arxiv_id = st.session_state.arxiv_id
            logger = st.session_state.process_logger
            
            markdown, used_tex = process_arxiv(arxiv_id, logger)
            
            st.session_state.result_markdown = markdown
            st.session_state.used_fallback = not used_tex
            st.session_state.processing = False
            st.rerun()
        
        # Results
        if st.session_state.result_markdown is not None:
            logger = st.session_state.process_logger
            arxiv_id = st.session_state.arxiv_id
            
            # Status badge
            if st.session_state.used_fallback:
                st.markdown("""
                <div class="status-badge warning">
                    ⚠ TeX source unavailable · Converted via PDF fallback
                </div>
                """, unsafe_allow_html=True)
            else:
                st.markdown("""
                <div class="status-badge success">
                    ✓ Converted from TeX source
                </div>
                """, unsafe_allow_html=True)
            
            # Tabs
            tab1, tab2 = st.tabs(["Preview 🌟", "Raw Code 💻"])
            
            with tab1:
                st.markdown("""
                <div class="preview-card">
                    <div class="preview-content">
                """, unsafe_allow_html=True)
                st.markdown(st.session_state.result_markdown, unsafe_allow_html=True)
                st.markdown("""
                    </div>
                </div>
                """, unsafe_allow_html=True)
            
            with tab2:
                st.markdown(f"""
                <div class="raw-card">
                    <div class="raw-header">
                        <span class="raw-title">arXiv:{arxiv_id}.md</span>
                        {create_download_link(st.session_state.result_markdown, f"{arxiv_id}.md")}
                    </div>
                    <textarea class="raw-code" readonly spellcheck="false">{st.session_state.result_markdown}</textarea>
                </div>
                """, unsafe_allow_html=True)
            
            # Logs
            with st.expander("📋 Process Logs", expanded=False):
                st.markdown(f"""
                <div class="logs-content">
                    {logger.get_logs_html()}
                </div>
                """, unsafe_allow_html=True)
        
        st.markdown('</div>', unsafe_allow_html=True)

    # Auto-focus script
    st.markdown("""
    <script>
    // Auto-focus input on load
    document.addEventListener('DOMContentLoaded', function() {
        const input = document.querySelector('input[placeholder*="arXiv"]');
        if (input) input.focus();
    });
    
    // Smooth scroll for anchor links
    document.querySelectorAll('a[href^="#"]').forEach(anchor => {
        anchor.addEventListener('click', function(e) {
            e.preventDefault();
            document.querySelector(this.getAttribute('href')).scrollIntoView({
                behavior: 'smooth'
            });
        });
    });
    </script>
    """, unsafe_allow_html=True)


if __name__ == "__main__":
    main()