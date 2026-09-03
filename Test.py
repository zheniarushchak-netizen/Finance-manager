import streamlit as st

st.title("Моя тестова сторінка 🐍")

name = st.text_input("Введи своє ім’я")

if st.button("Натисни мене"):
    if name:
        st.success(f"Привіт,сосав? {name}!")
    else:
        st.warning("Спочатку введи ім’я")
