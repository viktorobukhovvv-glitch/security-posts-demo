from app.database import init_db, reset_demo_data


def main() -> None:
    init_db()
    reset_demo_data()
    print("Демо-данные сброшены.")


if __name__ == "__main__":
    main()
